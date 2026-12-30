"""Black-box contracts for the read-only app.log aggregation command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/story_delivery_report.py"
BASE = {
    "timestamp": "2026-12-21T08:00:00Z",
    "event": "story_delivery",
    "schema_version": 1,
    "logger": "story.delivery",
    "entry": "daily",
    "language": "zh",
    "quality_level": "expert",
    "model": "deepseek-v4-flash",
    "body_source": "model",
    "outcome": "delivered",
    "duration_ms": 940,
    "first_retained": True,
    "option_fallback": False,
    "option_repaired": False,
    "prompt_tokens": 24,
    "completion_tokens": 9,
    "cached_prompt_tokens": 7,
    "overlength": False,
    "truncated": False,
    "continuations": 0,
    "repairs": 0,
    "rewrites": 0,
    "calls": 3,
    "usage_calls": 3,
    "known_tokens": 33,
    "prose_calls": 1,
    "validation_calls": 1,
    "option_calls": 1,
}
WAIT = {
    "timestamp": "2026-12-21T08:00:00Z",
    "event": "story_wait",
    "schema_version": 1,
    "logger": "story.delivery",
    "entry": "daily",
    "language": "zh",
    "quality_level": "expert",
    "configured_model": "deepseek-v4-flash",
    "source": "generated",
    "outcome": "delivered",
    "transport": "sse",
    "duration_ms": 971,
}


def run(*rows: Any, args: tuple[str, ...] = ()) -> dict[str, Any]:
    stream = "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stream,
        text=True,
        capture_output=True,
        cwd=ROOT,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "private" not in proc.stdout + proc.stderr
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


def test_distinguishes_preservation_option_recovery_template_and_failed_commit() -> None:
    report = run(
        BASE,
        BASE | {"option_fallback": True, "body_source": "retained", "rewrites": 1},
        BASE | {"body_source": "template", "first_retained": False, "option_fallback": True},
        BASE | {"overlength": True, "repairs": 1, "first_retained": False},
        BASE
        | {"truncated": True, "continuations": 1, "outcome": "failed", "first_retained": False},
    )
    (group,) = report["deliveries"]
    assert group["jobs"] == 5 and group["delivered"] == 4 and group["failed"] == 1
    assert group["first_direct"] == {"numerator": 1, "denominator": 4, "rate": 0.25}
    assert group["first_retained"]["numerator"] == 2
    assert group["direct_per_attempt"] == {"numerator": 1, "denominator": 5, "rate": 0.2}
    assert group["body_fallback"]["numerator"] == 1
    assert group["option_fallback"]["numerator"] == 2
    assert group["overlength"]["rate"] == group["truncation"]["rate"] == 0.2
    assert group["repairs"] == group["rewrites"] == 1
    assert group["mean_rewrites"] == 0.2
    assert group["usage"]["calls"] == 15
    assert group["usage"]["tokens_per_success"] == 41.25
    assert group["usage"]["cost_per_success"] is None
    assert group["usage"]["prompt_tokens"] == 120
    assert group["usage"]["completion_tokens"] == 45
    assert group["usage"]["cached_prompt_tokens"] == 35
    assert report["independent_labels"]["false_rejection_rate"] is None
    assert report["independent_labels"]["missed_violation_rate"] is None


def test_incomplete_usage_never_reports_zero_cost_or_omits_failed_attempts() -> None:
    report = run(BASE, BASE | {"usage_calls": 1, "known_tokens": 11, "outcome": "failed"})
    usage = report["deliveries"][0]["usage"]
    assert usage["usage_calls"] == 4 and usage["calls"] == 6
    assert usage["known_tokens"] == 44
    assert usage["total_tokens"] is None and usage["tokens_per_success"] is None
    assert usage["prompt_tokens"] is usage["completion_tokens"] is None


def test_server_wait_and_producer_are_separate_with_nearest_rank_percentiles() -> None:
    report = run(
        BASE,
        BASE | {"entry": "prefetch", "outcome": "ready"},
        BASE | {"entry": "demanded_prefetch", "outcome": "stale"},
        BASE | {"language": "en"},
        BASE | {"quality_level": "fast"},
        BASE | {"model": "gpt-4o-mini"},
        *(WAIT | {"duration_ms": i * 10} for i in range(1, 21)),
        WAIT | {"source": "existing"},
        WAIT | {"source": "prefetch"},
        WAIT | {"duration_ms": 99999, "outcome": "timeout"},
    )
    assert len(report["deliveries"]) == 6
    ready = next(g for g in report["deliveries"] if g["entry"] == "prefetch")
    assert ready["ready"] == 1 and ready["delivered"] == 0
    assert ready["usage"]["tokens_per_success"] is None
    stale = next(g for g in report["deliveries"] if g["entry"] == "demanded_prefetch")
    assert stale["stale"] == 1 and stale["body_fallback"]["rate"] is None
    assert len(report["subscriber_waits"]) == 3
    wait = next(g for g in report["subscriber_waits"] if g["source"] == "generated")
    assert wait["subscriptions"] == 21 and wait["timeout"] == 1
    assert wait["delivered_ms"] == {"samples": 20, "p50": 100, "p95": 190, "mean": 105}


def test_does_not_echo_untrusted_log_fields_or_count_unrelated_rows() -> None:
    poison = "private-json"
    report = run(
        BASE
        | {
            "model": poison,
            "user_id": 1,
            "operation_id": poison,
            "message": poison,
            "entry": poison,
            "language": poison,
            "quality_level": poison,
        },
        BASE | {"event": "story_generation", "persisted": False},
        BASE | {"event": "model_call", "request_id": poison},
        BASE | {"schema_version": 44},
        BASE | {"duration_ms": -4},
        BASE | {"duration_ms": float("inf")},
        BASE | {"prose_calls": True},
        BASE | {"known_tokens": poison},
        BASE | {"usage_calls": 17},
        BASE | {"logger": "user"},
        "[",
        poison,
        "{}",
        poison * 150000,
    )
    (group,) = report["deliveries"]
    assert group["jobs"] == 1
    assert all(group[k] == "unknown" for k in ("entry", "language", "quality_level", "model"))
    assert report["records"]["accepted"] == 1
    assert report["records"]["invalid"] == 5
    assert report["records"]["unsupported"] == 1
    assert report["records"]["malformed"] == 3


def test_utc_window_is_start_inclusive_end_exclusive_and_files_are_read_only(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private-app.log"
    data = "\n".join(
        json.dumps(BASE | {"timestamp": t})
        for t in (
            "2026-12-21T07:59:59Z",
            "2026-12-21T16:00:00+08:00",
            "2026-12-21T09:00:00Z",
        )
    )
    path.write_text(data, encoding="utf-8")
    report = run(
        args=("--start", "2026-12-21T08:00:00Z", "--end", "2026-12-21T09:00:00Z", str(path))
    )
    assert path.read_text(encoding="utf-8") == data
    assert report["records"]["outside_window"] == 2
    assert report["deliveries"][0]["jobs"] == 1


def test_no_cost_claim_for_incomplete_work_or_unknown_token_splits() -> None:
    report = run(
        BASE | {"incomplete": True},
        BASE | {"model": "gpt-4o-mini", "cached_prompt_tokens": None},
        BASE | {"quality_level": "fast", "completion_tokens": 300},
    )
    incomplete = next(
        g
        for g in report["deliveries"]
        if g["model"] == "deepseek-v4-flash" and g["quality_level"] == "expert"
    )
    assert incomplete["usage"]["incomplete_jobs"] == 1
    assert incomplete["usage"]["total_tokens"] is incomplete["usage"]["tokens_per_success"] is None
    no_cache = next(g for g in report["deliveries"] if g["model"] == "gpt-4o-mini")
    assert (
        no_cache["usage"]["prompt_tokens"] == 24
        and no_cache["usage"]["cached_prompt_tokens"] is None
    )
    inconsistent = next(g for g in report["deliveries"] if g["quality_level"] == "fast")
    assert (
        inconsistent["usage"]["prompt_tokens"] is inconsistent["usage"]["completion_tokens"] is None
    )


def test_empty_input_and_file_errors_never_disclose_paths_or_fabricate_zeroes(
    tmp_path: Path,
) -> None:
    empty = run("{}", "not json")
    assert not empty["deliveries"] and not empty["subscriber_waits"]
    missing = tmp_path / "private"
    for args in ([str(missing)], ["--start", "2025-01-01"], [str(missing)] * 2):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=30,
        )
        assert proc.returncode != 0 and "private" not in proc.stderr + proc.stdout


def test_extra_prose_request_disqualifies_direct_first_delivery() -> None:
    report = run(BASE | {"prose_calls": 2, "calls": 4})
    (group,) = report["deliveries"]
    assert group["first_direct"]["rate"] == 0
    assert group["first_retained"]["rate"] == 1


def test_impossible_outcomes_cannot_turn_prefetch_into_an_actual_delivery() -> None:
    report = run(
        BASE | {"outcome": "ready"},
        BASE | {"entry": "prefetch"},
        BASE | {"option_repaired": 1},
        BASE | {"entry": "daily", "outcome": "stale"},
    )
    assert not report["deliveries"] and report["records"]["invalid"] == 4


RATE = {
    "start": "2026-12-21T07:00:00Z",
    "end": "2026-12-21T09:00:00Z",
    "cache_hit": 0.5,
    "cache_miss": 2,
    "output": 4,
}
METERED = BASE | {"uncached_prompt_tokens": 17}


def prices(tmp_path: Path, *periods: dict[str, Any]) -> tuple[str, str]:
    path = tmp_path / "private-prices.json"
    data = {"currency": "CNY", "per_million": {str(BASE["model"]): periods}}
    path.write_text(json.dumps(data), encoding="utf-8")
    return "--prices", str(path)


def test_price_each_job_in_its_own_period_and_include_failed_work(tmp_path: Path) -> None:
    later = {
        "start": "2026-12-21T17:00:00+08:00",
        "end": "2026-12-21T10:00:00Z",
        "cache_hit": 1,
        "cache_miss": 5,
        "output": 10,
    }
    args = prices(tmp_path, later, RATE)
    before = Path(args[1]).read_bytes()
    rows = (
        METERED,
        METERED | {"outcome": "failed"},
        METERED | {"timestamp": "2026-12-21T09:00:02Z"},
        METERED | {"model": "deepseek-v4-pro"},
        WAIT,
    )
    original = run(*rows)
    report = run(*rows, args=args)
    priced, unknown = report["deliveries"]
    # 2 x (7 x .5 + 17 x 2 + 9 x 4) + (7 x 1 + 17 x 5 + 9 x 10)
    assert priced["usage"]["cost_per_success"] == 0.0001645
    assert report.pop("cost_currency") == "CNY"
    assert unknown["usage"]["cost_per_success"] is None
    priced["usage"]["cost_per_success"] = None
    assert report == original
    assert Path(args[1]).read_bytes() == before
    uncached = METERED | {"cached_prompt_tokens": 0, "uncached_prompt_tokens": 24}
    assert run(uncached, args=args)["deliveries"][0]["usage"]["cost_per_success"] == 0.000084


def test_missing_or_ambiguous_pricing_and_usage_remain_unknown(tmp_path: Path) -> None:
    args = prices(tmp_path, RATE)
    uncertain = [
        BASE,
        METERED | {"timestamp": "2026-12-21T09:00:00Z"},
        METERED | {"timestamp": "2026-12-21T07:00:00.5Z"},
        METERED | {"uncached_prompt_tokens": 21},
        METERED | {"cached_prompt_tokens": None},
        METERED | {"prompt_tokens": None},
        METERED | {"usage_calls": 2},
        METERED | {"incomplete": True},
        METERED | {"completion_tokens": 10},
    ]
    for job in uncertain:
        report = run(METERED, job | {"outcome": "failed"}, args=args)
        (group,) = report["deliveries"]
        assert group["usage"]["cost_per_success"] is None
        assert group["jobs"] == 2 and group["delivered"] == 1
    missing = {k: v for k, v in METERED.items() if k != "usage_calls"}
    incomplete = run(METERED, missing, args=args)
    assert incomplete["records"]["invalid"] == 1
    assert incomplete["deliveries"][0]["usage"]["cost_per_success"] is None
    never = run(
        METERED | {"outcome": "failed"},
        METERED | {"entry": "prefetch", "outcome": "ready"},
        METERED | {"model": "mixed"},
        METERED | {"model": "private-model"},
        args=args,
    )
    assert all(g["usage"]["cost_per_success"] is None for g in never["deliveries"])
    for periods in (
        [RATE, RATE | {"start": "2026-12-21T07:59:59.500Z"}],
        [{k: v for k, v in RATE.items() if k != "output"}],
        [RATE | {"output": None}],
        [RATE | {"cache_hit": True}],
        [RATE | {"cache_miss": -2}],
        [RATE | {"cache_miss": float("nan")}],
        [RATE | {"start": "2026-12-21T07:00:00"}],
        [RATE | {"currency": "private"}],
    ):
        result = run(METERED, args=prices(tmp_path, *periods))
        assert result["deliveries"][0]["usage"]["cost_per_success"] is None


def test_unreadable_price_input_never_echoes_paths_or_private_data(tmp_path: Path) -> None:
    path = tmp_path / "private"
    for data in (None, b"private text", b'{"currency":"CNY","currency":"private"}'):
        if data is not None:
            path.write_bytes(data)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--prices", str(path)],
            input="",
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=30,
        )
        assert proc.returncode == 2
        assert not proc.stdout and "private" not in proc.stderr


def test_same_log_from_two_links_is_not_double_counted(tmp_path: Path) -> None:
    original = tmp_path / "private-original.log"
    alias = tmp_path / "private-rotation.log"
    original.write_text(json.dumps(BASE) + "\n", encoding="utf-8")
    os.link(original, alias)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(original), str(alias)],
        text=True,
        capture_output=True,
        cwd=ROOT,
        timeout=30,
    )
    assert result.returncode == 2
    assert not result.stdout and "private" not in result.stderr


def test_a_duplicate_json_field_cannot_change_record_outcome() -> None:
    duplicate = '{"outcome":"failed",' + json.dumps(BASE)[1:]
    result = run(duplicate, WAIT)
    assert result["records"]["malformed"] == 1
    assert result["records"]["accepted"] == 1
    assert not result["deliveries"]


@pytest.mark.parametrize("missing", ["usage_calls", "calls", "known_tokens"])
def test_invalid_failure_in_same_group_disqualifies_complete_usage(missing: str) -> None:
    broken = {**BASE, "outcome": "failed"}
    del broken[missing]
    report = run(BASE, broken, BASE | {"language": "en"})
    assert report["records"]["invalid"] == 1
    groups = {row["language"]: row["usage"] for row in report["deliveries"]}
    assert groups["en"]["total_tokens"] == 33
    assert groups["zh"]["known_tokens"] == 33
    for field in ("tokens_per_success", "total_tokens", "cost_per_success", "prompt_tokens"):
        assert groups["zh"][field] is None


@pytest.mark.parametrize("conflict", [{"body_source": "template"}, {"prose_calls": 0}])
def test_impossible_direct_delivery_does_not_inflate_the_rate(conflict: dict[str, Any]) -> None:
    report = run(BASE | conflict)
    assert report["records"]["invalid"] == 1
    assert report["deliveries"] == []


def test_options_between_files_and_unknown_options_do_not_echo_private_paths(tmp_path: Path) -> None:
    files = [tmp_path / f"private-{n}.log" for n in range(2)]
    for path in files:
        path.write_text(json.dumps(BASE) + "\n", encoding="utf-8")
    invalid = subprocess.run(
        [sys.executable, str(SCRIPT), "--private-unknown", str(files[0])],
        text=True, capture_output=True, cwd=ROOT, timeout=30,
    )
    assert invalid.returncode == 2
    assert "private" not in invalid.stdout + invalid.stderr
    data = run(args=(str(files[0]), *prices(tmp_path, RATE), str(files[1])))
    assert data["records"]["accepted"] == 2


def test_unanchored_replay_counts_only_observed_continuation_jobs() -> None:
    continued = BASE | {
        "calls": 4, "prose_calls": 2, "truncated": True, "continuations": 1, "first_retained": False,
    }
    (group,) = run(
        BASE,
        continued,  # Older deployments and explicitly requested echoes have no observation.
        continued | {"unanchored_replay": True},
        continued | {"unanchored_replay": False, "outcome": "failed"},
        continued | {"unanchored_replay": "private"},
        continued | {"unanchored_replay": True, "incomplete": True},
        continued | {"unanchored_replay": True, "truncated": False},
        continued | {"unanchored_replay": True, "prose_calls": 1},
        BASE | {"unanchored_replay": True},  # A normal draft is not a continuation.
    )["deliveries"]
    assert group["unanchored_replay"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert run(BASE, continued)["deliveries"][0]["unanchored_replay"]["rate"] is None
