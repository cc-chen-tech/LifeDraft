"""Summarize story_delivery diagnostics and optional independent labels (see docs/story-delivery-metrics.md)."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from src.observability.model_telemetry import valid_token_counts

Row = Mapping[str, Any]
_COUNTERS = (
    "drafts", "advisories", "local_edits", "condensations", "full_rewrites", "semantic_reviews",
    "reused_candidates", "options", "continuations", "model_calls", "failed_calls", "retry_calls", "continuation_calls",
)


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _ratio(count: int, total: int) -> dict[str, Any]:
    return {"numerator": count, "denominator": total, "rate": count / total if total else None}


def _times(values: list[float]) -> dict[str, Any]:
    values.sort()
    return {
        "samples": len(values),
        "mean": statistics.fmean(values) if values else None,
        "p50": statistics.median(values) if values else None,
        "p95": values[math.ceil(0.95 * len(values)) - 1] if values else None,
    }


def _price(row: Row, label: Row) -> tuple[Optional[Decimal], bool]:
    """Only an actual bill or verified flat rates for ALL attempts can price a delivery."""
    if _number(label.get("billed_usd")):
        return Decimal(str(label["billed_usd"])), False
    rates = label.get("rates_per_million_usd")
    keys = ("prompt", "completion")
    if not isinstance(rates, dict) or not all(_number(rates.get(k)) for k in keys):
        return None, True
    if not row.get("model_calls") or any(
        row.get(f"missing_{k}_calls") != 0 or not _number(row.get(f"{k}_tokens")) for k in keys
    ):
        return None, False
    cost = sum(Decimal(str(rates[k])) * row[f"{k}_tokens"] for k in keys)
    return cost / 1_000_000, False


def _checked_usage(row: Row) -> Row:
    calls = row.get("model_calls", 0)
    kinds = ("prompt", "completion", "total")
    if valid_token_counts(row):
        return row
    return {**row, **{f"{k}_tokens": None for k in kinds}, **{f"missing_{k}_calls": calls for k in kinds}}


def _identity(row: Row) -> tuple[Any, ...]:
    return row.get("operation_id"), row.get("user_id"), row.get("game_id")


def summarize(records: Iterable[Row], *, labels: Optional[Mapping[str, Row]] = None) -> dict[str, Any]:
    """Accept unsorted, possibly overlapping rotations. Never output input strings or identifiers."""
    deliveries: dict[str, Row] = {}
    terminals: dict[tuple[Any, ...], set[bool]] = defaultdict(set)
    for row in records:
        if row.get("event") == "story_delivery" and row.get("delivery_id"):
            deliveries[row["delivery_id"]] = _checked_usage(row)
        elif (row.get("event") == "story_operation" and row.get("operation_id")
              and row.get("phase") in {"delivery", "replacement"} and row.get("outcome") in {"completed", "failed"}):
            if row["outcome"] == "failed" or isinstance(row.get("persisted"), bool):
                terminals[_identity(row)].add(row["outcome"] == "completed" and row["persisted"])
    rows = deliveries.values()
    identities = Counter(map(_identity, rows))
    count = len(rows)
    report = {k: sum(row.get(k, 0) for row in rows) for k in _COUNTERS}
    generated = delivered = unknown = fallback = 0
    candidates = returned = direct = confirmed_candidates = 0
    adjudicated = acceptable = rejected = reviewed_rewrites = unnecessary = missing_rates = 0
    generation_ms: list[float] = []
    client_ms: list[float] = []
    costs: list[Decimal] = []
    for key, row in deliveries.items():
        label = (labels or {}).get(key, {})
        success = row["outcome"] == "success"
        generated += success
        fallback += row.get("used_fallback") is True
        identity = _identity(row)
        # A shared request/operation identifier cannot disambiguate separate generation steps.
        outcomes = terminals.get(identity, set())
        terminal = next(iter(outcomes)) if identities[identity] == len(outcomes) == 1 else None
        confirmed = label.get("delivered", terminal)
        if not success or terminal is False:
            confirmed = False
        delivered += confirmed is True
        unknown += type(confirmed) is not bool
        if row["drafts"]:
            candidates += 1
            returned += success and row["first_draft_direct"] is True
            confirmed_candidates += type(confirmed) is bool
            direct += confirmed is True and row["first_draft_direct"] is True
        if _number(row.get("duration_ms")):
            generation_ms.append(row["duration_ms"])
        if _number(label.get("client_wait_ms")):
            client_ms.append(label["client_wait_ms"])

        # Only external per-draft labels yield ground truth. Truncated indices remain unassessed.
        judgments = label.get("drafts", {})
        sources = row.get("rewrite_sources", [])
        blocked = set(row.get("rejected_drafts", [])) | set(sources)
        truncated = row.get("full_rewrites", 0) > len(sources)
        coverage = row.get("rejection_coverage", 0)
        for index in range(1, min(row["drafts"], 64) + 1):
            verdict = judgments.get(str(index))
            if type(verdict) is not bool or (truncated and index > coverage and index not in blocked):
                continue
            adjudicated += 1
            acceptable += verdict
            rejected += verdict and index in blocked
            rewrites = sources.count(index)
            reviewed_rewrites += rewrites
            if verdict:
                unnecessary += rewrites
        price, missing = _price(row, label)
        missing_rates += missing
        if price is not None:
            costs.append(price)

    for kind in ("prompt", "completion", "total"):
        field = f"{kind}_tokens"
        missing_field = f"missing_{kind}_calls"
        known = [row[field] for row in rows if _number(row.get(field))]
        report[field] = sum(known) if known else None
        report[missing_field] = sum(row.get(missing_field, row["model_calls"]) for row in rows)
    all_confirmed = delivered > 0 and not unknown
    unmetered = sum(not row.get("model_calls") or not _number(row.get("total_tokens")) for row in rows)
    complete_usage = not report["missing_total_calls"] and not unmetered
    assessed = reviewed_rewrites or (adjudicated and not report["full_rewrites"])
    return {
        **report, "operations": count, "generated": generated, "delivered": delivered,
        "failed": count - delivered - unknown, "unknown_delivery": unknown,
        "first_draft_return": _ratio(returned, candidates),
        "first_draft_delivery": _ratio(direct, confirmed_candidates),
        "fallback": _ratio(fallback, count),
        "adjudicated_drafts": adjudicated, "false_rejection": _ratio(rejected, acceptable),
        "adjudicated_rewrites": reviewed_rewrites, "unnecessary_rewrites": unnecessary if assessed else None,
        "generation_ms": _times(generation_ms), "client_wait_ms": _times(client_ms),
        "unmetered_operations": unmetered,
        "tokens_per_success": report["total_tokens"] / delivered if all_confirmed and complete_usage else None,
        "known_cost_usd": float(sum(costs)) if costs else None, "missing_rate_operations": missing_rates,
        "unpriced_operations": count - len(costs),
        "cost_per_success_usd": float(sum(costs) / delivered) if all_confirmed and len(costs) == count else None,
    }


def _records(paths: Iterable[Path]) -> Iterator[Row]:
    for path in paths:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # Older non-JSON lines can share a rotation.
                if isinstance(row, dict):
                    yield row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, help="JSON object keyed by delivery_id")
    parser.add_argument("logs", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        labels = json.loads(args.labels.read_text(encoding="utf-8")) if args.labels else None
        report = summarize(_records(args.logs), labels=labels)
        if not report["operations"]:
            parser.exit(1, "No story_delivery events found.\n")
        print(json.dumps(report, allow_nan=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        parser.exit(2, "Cannot read story delivery logs or labels. Check the paths and format.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
