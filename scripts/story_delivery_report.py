#!/usr/bin/env python3
"""Read anonymous producer and subscriber events from app.log rotations or stdin."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, BinaryIO, Iterator, NoReturn, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.observability.story_delivery import EDITS, ENTRIES, MODELS, WAIT_SOURCES

COUNTS = (
    "calls",
    "usage_calls",
    "known_tokens",
    "prose_calls",
    "validation_calls",
    "option_calls",
    "repairs",
    "rewrites",
    "continuations",
)
BODY_SOURCES = {"model", "template", "retained"}
DIMENSIONS = {
    "entry": ENTRIES,
    "language": {"en", "zh"},
    "quality_level": {"fast", "expert", "master"},
}
PRODUCER = {**DIMENSIONS, "model": {*MODELS, "mixed", "none"}}
SUBSCRIBER = {
    **DIMENSIONS,
    "configured_model": MODELS,
    "transport": {"sync", "sse"},
    "source": WAIT_SOURCES,
}
MAX_BYTES = 1024 * 1024


def _instant(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError
    return moment


@dataclass(frozen=True)
class _Price:
    start: datetime
    end: datetime
    hit: Decimal
    miss: Decimal
    output: Decimal


def _reportable(value: Decimal) -> bool:
    """An explicit zero is valid. Never turn a nonzero price into zero or infinity."""
    return value == 0 or 0 < float(value) < math.inf


def _period(row: Any) -> _Price:
    keys = ("cache_hit", "cache_miss", "output")
    if not isinstance(row, dict) or set(row) != {"start", "end", *keys}:
        raise ValueError
    start, end = _instant(row["start"]), _instant(row["end"])
    amounts = [row[k] for k in keys]
    if start >= end or any(not isinstance(v, Decimal) or not _reportable(v) for v in amounts):
        raise ValueError
    return _Price(start, end, *amounts)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(items)
    if len(data) != len(items):
        raise ValueError
    return data


def _prices(path: Path) -> tuple[str, dict[str, list[_Price]]]:
    with path.open("rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw, parse_int=Decimal, parse_float=Decimal, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict)
        or data.get("currency") not in ("CNY", "USD")
        or not isinstance(data.get("per_million"), dict)
    ):
        raise ValueError
    rates: dict[str, list[_Price]] = {}
    for model, rows in data["per_million"].items():
        if model not in MODELS or not isinstance(rows, list):
            continue
        try:
            rates[model] = [_period(row) for row in rows]
        except ValueError:
            # A broken period could hide a second applicable price.
            continue
    return data["currency"], rates


def _applicable(prices: list[_Price], end: datetime, elapsed_ms: float) -> Optional[_Price]:
    # The terminal log has no per-call timestamps. Require a single price
    # covering the entire worker, including retries and failed requests.
    try:
        start = end - timedelta(milliseconds=elapsed_ms)
    except OverflowError:
        return None
    matches = [p for p in prices if p.start <= end and start < p.end]
    if len(matches) == 1 and matches[0].start <= start and end < matches[0].end:
        return matches[0]
    return None


def _rate(n: int, d: int) -> dict[str, Any]:
    return {"numerator": n, "denominator": d, "rate": n / d if d else None}


def _latency(data: list[float]) -> dict[str, Any]:
    values = sorted(data)
    n = len(values)
    return {
        "samples": n,
        "mean": round(sum(values) / n, 2) if n else None,
        "p50": values[math.ceil(n * 0.50) - 1] if n else None,
        "p95": values[math.ceil(n * 0.95) - 1] if n else None,
    }


@dataclass
class _Group:
    counts: Counter[str] = field(default_factory=Counter)
    elapsed: list[float] = field(default_factory=list)
    delivered_ms: list[float] = field(default_factory=list)
    cost_millionths: Optional[Decimal] = Decimal(0)
    invalid_usage: bool = False

    def add(self, r: dict[str, Any], price: Optional[_Price] = None) -> None:
        outcome = r["outcome"]
        c = self.counts
        c[outcome] += 1
        self.elapsed.append(r["duration_ms"])
        if outcome == "delivered":
            self.delivered_ms.append(r["duration_ms"])
        if r["event"] == "story_wait":
            return
        for key in COUNTS:
            c[key] += r[key]
        c["incomplete"] += int(r.get("incomplete", False))
        charge = None
        prompt, completion, cached = (
            r.get(k) for k in ("prompt_tokens", "completion_tokens", "cached_prompt_tokens")
        )
        if (
            type(prompt) is int
            and type(completion) is int
            and prompt >= 0
            and completion >= 0
            and prompt + completion == r["known_tokens"]
        ):
            c["prompt"] += prompt
            c["completion"] += completion
            if type(cached) is int and 0 <= cached <= prompt:
                c["cached"] += cached
                miss = r.get("uncached_prompt_tokens")
                if price and r["calls"] and type(miss) is int and miss == prompt - cached:
                    charge = cached * price.hit + miss * price.miss + completion * price.output
            else:
                c["cache_unknown"] += 1
        else:
            c["split_unknown"] += 1
        if charge is None:
            self.cost_millionths = None
        elif self.cost_millionths is not None:
            self.cost_millionths += charge
        if r["prose_calls"]:
            c["attempted"] += 1
            c["overlength"] += r["overlength"]
            c["truncated"] += r["truncated"]
            replay = r.get("unanchored_replay")
            if (
                type(replay) is bool
                and r["truncated"]
                and 0 < r["continuations"] < r["prose_calls"]
                and not r.get("incomplete", False)
            ):
                c["unanchored_observed"] += 1
                c["unanchored_replay"] += replay
        if outcome not in {"ready", "delivered"}:
            return
        if r["option_fallback"] is not None:
            c["options_known"] += 1
            c["option_fallback"] += r["option_fallback"]
        if type(r.get("option_repaired")) is bool:
            c["repair_known"] += 1
            c["option_repaired"] += r["option_repaired"]
        if r["body_source"] not in BODY_SOURCES:
            c["existing" if r["body_source"] == "existing" else "unclassified"] += 1
            return
        c["bodies"] += 1
        c["templates"] += int(r["body_source"] == "template")
        if r["first_retained"] is not None:
            c["first_known"] += 1
            c["retained"] += r["first_retained"]
            if (
                r["first_retained"]
                and r["prose_calls"] == 1
                and not (r["repairs"] or r["rewrites"] or r["continuations"])
            ):
                c["direct"] += 1

    def deliveries(self) -> dict[str, Any]:
        c = self.counts
        n = len(self.elapsed)
        tokens = (
            c["known_tokens"]
            if c["calls"]
            and c["usage_calls"] == c["calls"]
            and not c["incomplete"]
            and not self.invalid_usage
            else None
        )
        split = tokens is not None and not c["split_unknown"]
        cost = None
        if self.cost_millionths is not None and tokens is not None and c["delivered"]:
            amount = self.cost_millionths / (1_000_000 * c["delivered"])
            if _reportable(amount):
                cost = float(amount)
        return {
            "jobs": n,
            "worker_ms": _latency(self.elapsed),
            **{
                k: c[k]
                for k in (
                    "delivered",
                    "failed",
                    "stale",
                    "ready",
                    "preview",
                    "existing",
                    "unclassified",
                )
            },
            "first_direct": _rate(c["direct"], c["first_known"]),
            "direct_per_attempt": _rate(c["direct"], c["attempted"]),
            "first_retained": _rate(c["retained"], c["first_known"]),
            "body_fallback": _rate(c["templates"], c["bodies"]),
            "option_fallback": _rate(c["option_fallback"], c["options_known"]),
            "option_repaired": _rate(c["option_repaired"], c["repair_known"]),
            "overlength": _rate(c["overlength"], c["attempted"]),
            "truncation": _rate(c["truncated"], c["attempted"]),
            "unanchored_replay": _rate(c["unanchored_replay"], c["unanchored_observed"]),
            "rewrites": c["rewrites"],
            "mean_rewrites": c["rewrites"] / n,
            "repairs": c["repairs"],
            "continuations": c["continuations"],
            "usage": {
                **{k: c[k] for k in COUNTS if k.endswith("calls")},
                "incomplete_jobs": c["incomplete"],
                "known_tokens": c["known_tokens"],
                "total_tokens": tokens,
                "tokens_per_success": (
                    tokens / c["delivered"] if c["delivered"] and tokens is not None else None
                ),
                "prompt_tokens": c["prompt"] if split else None,
                "completion_tokens": c["completion"] if split else None,
                "cached_prompt_tokens": c["cached"] if split and not c["cache_unknown"] else None,
                "cost_per_success": cost,
            },
        }

    def waits(self) -> dict[str, Any]:
        return {
            "subscriptions": len(self.elapsed),
            **{k: self.counts[k] for k in ("delivered", "failed", "timeout")},
            "delivered_ms": _latency(self.delivered_ms),
            "all_ms": _latency(self.elapsed),
        }


def _valid(r: dict[str, Any], producer: bool) -> bool:
    duration = r.get("duration_ms")
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not 0 <= duration <= 10**12
    ):
        return False
    if not producer:
        return r.get("outcome") in ("delivered", "failed", "timeout")
    if any(type(r.get(k)) is not int or not 0 <= r[k] <= 10**12 for k in COUNTS):
        return False
    outcomes: tuple[str, ...] = (
        ("failed", "stale", "ready")
        if r.get("entry") in ("prefetch", "demanded_prefetch")
        else ("delivered", "failed")
    )
    if r.get("entry") == "opening":
        outcomes = ("failed", "ready")
    elif isinstance(r.get("entry"), str) and r["entry"] in EDITS:
        outcomes = ("failed", "delivered", "preview")
    return (
        r.get("outcome") in outcomes
        and (r.get("option_repaired") is None or type(r["option_repaired"]) is bool)
        and r["calls"] >= r["prose_calls"] + r["validation_calls"] + r["option_calls"]
        and r["calls"] >= r["usage_calls"]
        and r["continuations"] <= r["prose_calls"]
        and not (
            r.get("first_retained") is True
            and (not r["prose_calls"] or r.get("body_source") == "template")
        )
        and (r["usage_calls"] > 0 or not r["known_tokens"])
        and type(r.get("truncated")) is bool
        and type(r.get("overlength")) is bool
        and type(r.get("incomplete", False)) is bool
        and isinstance(r.get("body_source"), str)
        and all(
            k in r and (r[k] is None or type(r[k]) is bool)
            for k in ("first_retained", "option_fallback")
        )
    )


def _rows(stream: BinaryIO) -> Iterator[Any]:
    while data := stream.readline(MAX_BYTES + 1):
        if len(data) > MAX_BYTES:
            while data and not data.endswith(b"\n"):
                data = stream.readline(MAX_BYTES + 1)
            yield None
            continue
        try:
            yield json.loads(data, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            yield None


def _key(record: dict[str, Any], fields: dict[str, set[str]]) -> tuple[str, ...]:
    return tuple(
        record[k] if isinstance(record.get(k), str) and record[k] in allowed else "unknown"
        for k, allowed in fields.items()
    )


def report(
    streams: Iterator[BinaryIO],
    start: Optional[datetime],
    end: Optional[datetime],
    prices: Optional[dict[str, list[_Price]]] = None,
) -> dict[str, Any]:
    records = Counter(
        {
            k: 0
            for k in (
                "accepted",
                "ignored",
                "malformed",
                "invalid",
                "outside_window",
                "unsupported",
            )
        }
    )
    jobs: dict[tuple[str, ...], _Group] = defaultdict(_Group)
    invalid_groups: set[tuple[str, ...]] = set()
    waits: dict[tuple[str, ...], _Group] = defaultdict(_Group)
    for stream in streams:
        for r in _rows(stream):
            if not isinstance(r, dict):
                records["malformed"] += 1
                continue
            if r.get("logger") != "story.delivery" or r.get("event") not in (
                "story_delivery",
                "story_wait",
            ):
                records["ignored"] += 1
                continue
            if type(r.get("schema_version")) is not int or r["schema_version"] != 1:
                records["unsupported"] += 1
                continue
            producer = r["event"] == "story_delivery"
            try:
                at = _instant(r.get("timestamp", ""))
            except ValueError:
                at = None
            if at is not None and ((start and at < start) or (end and at >= end)):
                records["outside_window"] += 1
                continue
            if at is None or not _valid(r, producer):
                records["invalid"] += 1
                if producer:
                    # A malformed attempt can hide both cost and token usage.
                    invalid_groups.add(_key(r, PRODUCER))
                continue
            if producer:
                key = _key(r, PRODUCER)
                periods = prices.get(key[-1]) if prices else None
                jobs[key].add(r, _applicable(periods, at, r["duration_ms"]) if periods else None)
            else:
                waits[_key(r, SUBSCRIBER)].add(r)
            records["accepted"] += 1
    for key in invalid_groups.intersection(jobs):
        jobs[key].invalid_usage = True
    return {
        "schema_version": 1,
        "records": records,
        "deliveries": [
            {**dict(zip(PRODUCER, key)), **group.deliveries()}
            for key, group in sorted(jobs.items())
        ],
        "subscriber_waits": [
            {**dict(zip(SUBSCRIBER, key)), **group.waits()} for key, group in sorted(waits.items())
        ],
        "independent_labels": {
            "qualified_first_delivery_rate": None,
            "false_rejection_rate": None,
            "missed_violation_rate": None,
        },
    }


def _streams(files: list[Path]) -> Iterator[BinaryIO]:
    if not files:
        yield sys.stdin.buffer
    seen: set[tuple[int, int]] = set()
    for path in files:
        with path.open("rb") as stream:
            identity = os.fstat(stream.fileno())
            key = (identity.st_dev, identity.st_ino)
            if key in seen:
                raise ValueError
            seen.add(key)
            yield stream


class _ReportParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse includes unexpected option names and paths in its errors.
        self.exit(2, "Invalid report arguments. See --help.\n")


def main() -> int:
    parser = _ReportParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "files", nargs="*", type=Path, help="Non-overlapping app.log files. Omit for stdin."
    )
    parser.add_argument("--start", help="Inclusive ISO timestamp with timezone.")
    parser.add_argument("--end", help="Exclusive ISO timestamp with timezone.")
    parser.add_argument("--prices", type=Path, help="Optional local price schedule in JSON.")
    args = parser.parse_intermixed_args()
    try:
        start = _instant(args.start) if args.start else None
        end = _instant(args.end) if args.end else None
        if start and end and start >= end:
            raise ValueError
        currency, prices = _prices(args.prices) if args.prices else (None, None)
        result = report(_streams(args.files), start, end, prices)
        if currency:
            result["cost_currency"] = currency
    except (ValueError, OSError, RuntimeError, DecimalException):
        hint = "files and price schedule" if args.prices else "unique files and time window"
        print(f"Unable to read inputs. Check {hint}.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
