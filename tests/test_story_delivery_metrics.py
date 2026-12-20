"""Story-operation accounting against the real diagnostic and telemetry boundaries."""
import json
import logging
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from config.logging_config import JsonLogFormatter
from scripts.story_delivery_report import summarize
from src.ai.budgets import GenerationBudgetExceeded
from src.ai.models import GameEvent
from src.observability.diagnostics import diagnostic_context, emit_diagnostic
from src.observability.model_telemetry import ModelCallContext, emit_model_call
from src.observability.request_context import bind_current_context
from src.observability.story_delivery import note_action, note_draft, observe_story_delivery


CALL = ModelCallContext("req", "op", "story", "generate", "provider", "openai-compatible", "test")


def _deliveries(caplog):
    return [json.loads(JsonLogFormatter().format(record)) for record in caplog.records
            if getattr(record, "event", "") == "story_delivery"]


def test_nested_generation_reports_one_delivery_with_every_physical_attempt(caplog):
    @observe_story_delivery("opening")
    def opening():
        note_draft(" ")
        emit_model_call(CALL, "failure", time.monotonic(), error=TimeoutError("sk-private"))
        emit_model_call(replace(CALL, retry_index=1), "failure", time.monotonic(), finish_reason="length",
                        usage={"prompt_tokens": 10, "completion_tokens": 30, "total_tokens": 40})
        note_action("continuation")
        emit_model_call(replace(CALL, retry_index=1), "success", time.monotonic(), continuation_index=1,
                        usage={"prompt_tokens": 15, "completion_tokens": 5})
        note_draft("不能写入日志的原始故事")
        note_action("advisory")
        note_action("sk-private")
        note_action("rejected")
        note_action("local_edit")
        note_draft("不能写入日志的修改稿")
        return "不能写入日志的修改稿"

    @observe_story_delivery("round")
    def generate():
        story = opening()
        note_action("semantic")
        emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 2})
        note_action("options")
        emit_model_call(CALL, "success", time.monotonic(),
                        usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
        emit_model_call(replace(CALL, phase="validation"), "failure", time.monotonic())
        emit_model_call(CALL, "failure", time.monotonic(), error=GenerationBudgetExceeded())
        return GameEvent(event_description=story, options=[{"text": "甲", "effects": {}}, {"text": "乙", "effects": {}}])

    with caplog.at_level("INFO", logger="diagnostic"), diagnostic_context(operation_id="op", user_id=7):
        assert generate().event_description == "不能写入日志的修改稿"
    row, = _deliveries(caplog)
    assert (row["phase"], row["outcome"], row["operation_id"], row["user_id"]) == ("round", "success", "op", 7)
    assert row["duration_ms"] >= 0
    assert row["drafts"] == 2 and not row["first_draft_direct"]
    assert row["rejected_drafts"] == [1]
    assert row["advisories"] == row["local_edits"] == row["semantic_reviews"] == row["options"] == 1
    assert (row["model_calls"], row["failed_calls"], row["retry_calls"], row["continuation_calls"]) == (5, 2, 1, 1)
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (30, 37, 69)
    assert (row["missing_prompt_calls"], row["missing_completion_calls"], row["missing_total_calls"]) == (2, 2, 1)
    assert "sk-private" not in str(row) and "不能写入日志" not in str(row)


def test_error_and_fallback_do_not_leak_into_subsequent_delivery(caplog):
    @observe_story_delivery("choice")
    def choose(mode):
        note_draft("原稿")
        if mode == "error":
            note_action("rejected")
            note_action("full_rewrite")
            raise ValueError("private")
        if mode == "fallback":
            note_action("fallback")
        return {"story_continuation": "原稿" if mode != "empty" else " "}

    with caplog.at_level("INFO", logger="diagnostic"):
        with pytest.raises(ValueError, match="private"):
            choose("error")
        note_action("full_rewrite")
        note_draft("outside")
        emit_model_call(CALL, "success", time.monotonic())
        choose("fallback")
        choose("empty")
        choose("direct")
    failed, fallback, empty, direct = _deliveries(caplog)
    assert len({row["delivery_id"] for row in (failed, fallback, empty, direct)}) == 4
    assert failed["outcome"] == empty["outcome"] == "failed" and "private" not in str(failed)
    assert failed["rewrite_sources"] == [1] and failed["full_rewrites"] == 1
    assert fallback["used_fallback"] and not fallback["first_draft_direct"]
    assert direct["first_draft_direct"] and not direct["used_fallback"]
    assert direct["drafts"] == 1 and direct["full_rewrites"] == direct["model_calls"] == 0


def test_parallel_and_copied_contexts_cannot_mutate_other_operations(caplog):
    @observe_story_delivery("rewrite")
    def rewrite(count):
        note_draft("原稿")
        for _ in range(count):
            note_action("condense")
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(bind_current_context(note_action, "fallback")).result()
        return "原稿" if not count else "原稿 "

    with caplog.at_level("INFO", logger="diagnostic"), ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(rewrite, [0, 3])) == ["原稿", "原稿 "]
    rows = _deliveries(caplog)
    assert sorted((r["condensations"], r["first_draft_direct"], r["used_fallback"]) for r in rows) == [
        (0, True, False), (3, False, False),
    ]


def test_diagnostic_sink_failure_neither_changes_result_nor_masks_exception(caplog):
    @observe_story_delivery("custom")
    def deliver(fail):
        if fail:
            raise ArithmeticError("original")
        return "内容"

    caplog.set_level("INFO", logger="diagnostic")
    logger = logging.getLogger("diagnostic")
    # The base handler cannot emit and raises NotImplementedError.
    handler = logging.Handler()
    logger.addHandler(handler)
    try:
        assert deliver(False) == "内容"
        with pytest.raises(ArithmeticError, match="original"):
            deliver(True)
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_many_unlabelled_rewrites_stay_bounded_and_missing_usage_stays_unknown(caplog):
    @observe_story_delivery("regenerate")
    def regenerate():
        for _ in range(1000):
            note_draft("同一份内容")
            note_action("rejected")
            note_action("full_rewrite")
        emit_model_call(CALL, "failure", time.monotonic())
        return None

    with caplog.at_level("INFO"):
        regenerate()
    row, = _deliveries(caplog)
    assert row["drafts"] == row["full_rewrites"] == 1000
    assert len(row["rejected_drafts"]) == len(row["rewrite_sources"]) == 64
    assert row["missing_total_calls"] == 1 and row.get("total_tokens") is None
    assert len(json.dumps(row)) < 4096


def test_generic_diagnostics_cannot_persist_option_text_and_rewrite_is_not_direct(caplog):
    generic = emit_diagnostic("unrelated", phase="generation", outcome="passed", options=["PrivateOption"])
    assert "PrivateOption" not in str(generic)

    @observe_story_delivery("round")
    def generate():
        note_draft("同稿")
        note_action("rejected")
        note_action("full_rewrite")
        note_draft("同稿")
        return "同稿"

    with caplog.at_level("INFO", logger="diagnostic"):
        generate()
    row, = _deliveries(caplog)
    assert not row["first_draft_direct"]


def test_provider_logs_can_reconcile_a_mixed_bill_without_copying_model_names(caplog):
    events = []

    @observe_story_delivery("opening")
    def generate():
        for model in ("a", "b"):
            events.append(emit_model_call(replace(CALL, model=model), "success", time.monotonic()))
        return "正文"

    with caplog.at_level("INFO", logger="diagnostic"):
        generate()
    row, = _deliveries(caplog)
    assert [(e["delivery_id"], e["delivery_call"]) for e in events] == [
        (row["delivery_id"], 1), (row["delivery_id"], 2)
    ]
    assert "model" not in row
    assert "delivery_id" not in emit_model_call(CALL, "success", time.monotonic())


def _record(key, **fields):
    """Independent JSONL contract, including one fully metered call."""
    return dict({
        "event": "story_delivery", "delivery_id": key, "operation_id": key, "phase": "round",
        "outcome": "success", "duration_ms": 100, "first_draft_direct": True, "used_fallback": False,
        "drafts": 1, "rejected_drafts": [], "full_rewrites": 0, "rewrite_sources": [],
        "model_calls": 1, "failed_calls": 0, "prompt_tokens": 10, "completion_tokens": 2,
        "total_tokens": 12, "missing_prompt_calls": 0, "missing_completion_calls": 0, "missing_total_calls": 0,
    }, **fields)


def test_offline_report_counts_adjudicated_drafts_and_charges_unsuccessful_work():
    rows = [
        _record("a"),
        _record("b", duration_ms=200, first_draft_direct=False, drafts=3, rejected_drafts=[1, 2],
                full_rewrites=2, rewrite_sources=[1, 2], model_calls=3, local_edits=1),
        _record("c", duration_ms=300, first_draft_direct=False, drafts=0, used_fallback=True),
        _record("d", duration_ms=400, first_draft_direct=False, outcome="failed", rejected_drafts=[1],
                failed_calls=1, prompt_tokens=None, completion_tokens=None, total_tokens=None,
                missing_prompt_calls=1, missing_completion_calls=1, missing_total_calls=1),
        {"event": "story_operation", "operation_id": "a", "phase": "delivery", "outcome": "completed", "persisted": True},
        {"event": "story_operation", "operation_id": "b", "phase": "delivery", "outcome": "failed", "persisted": False},
    ]
    labels = {
        "a": {"drafts": {"1": True}, "client_wait_ms": 120, "billed_usd": 0.12},
        "b": {"drafts": {"1": True, "2": False, "3": True}, "billed_usd": 0.10},
        "c": {"delivered": True, "client_wait_ms": 320, "billed_usd": 0.20},
        "d": {"billed_usd": 0.02},
    }
    report = summarize([*reversed(rows), rows[0]], labels=labels)
    assert (report["operations"], report["generated"], report["delivered"], report["failed"]) == (4, 3, 2, 2)
    assert report["first_draft_delivery"] == {"numerator": 1, "denominator": 3, "rate": 1 / 3}
    assert report["fallback"] == {"numerator": 1, "denominator": 4, "rate": 0.25}
    assert report["false_rejection"] == {"numerator": 1, "denominator": 3, "rate": 1 / 3}
    assert report["adjudicated_drafts"] == 4 and report["drafts"] == 5
    assert report["unnecessary_rewrites"] == 1 and report["adjudicated_rewrites"] == report["full_rewrites"] == 2
    assert report["generation_ms"]["mean"] == 250 and report["generation_ms"]["p95"] == 400
    assert report["client_wait_ms"]["mean"] == 220 and report["client_wait_ms"]["samples"] == 2
    assert report["model_calls"] == 6 and report["local_edits"] == 1
    assert report["total_tokens"] == 36 and report["missing_total_calls"] == 1
    assert report["tokens_per_success"] is None
    assert report["cost_per_success_usd"] == pytest.approx(0.22)


def test_missing_adjudication_or_delivery_never_becomes_zero_or_a_self_verdict():
    row = _record("x", first_draft_direct=False, drafts=2, rejected_drafts=[1], full_rewrites=1,
                  rewrite_sources=[1], acceptable=True, delivered=True, client_wait_ms=5, billed_usd=5)
    report = summarize([row])
    assert report["unknown_delivery"] == 1 and report["delivered"] == 0
    assert report["false_rejection"] == {"numerator": 0, "denominator": 0, "rate": None}
    assert report["unnecessary_rewrites"] is None and report["adjudicated_rewrites"] == 0
    assert report["client_wait_ms"]["samples"] == 0 and report["client_wait_ms"]["mean"] is None
    assert report["first_draft_delivery"]["rate"] is None and report["first_draft_return"]["rate"] == 0
    assert report["missing_rate_operations"] == 1 and report["cost_per_success_usd"] is None
    assert summarize([])["fallback"]["rate"] is None


def test_only_complete_confirmed_rates_and_usage_can_price_a_story():
    labels = {"x": {"delivered": True, "rates_per_million_usd": {"prompt": 1, "completion": 5}}}
    priced = summarize([_record("x")], labels=labels)
    assert priced["cost_per_success_usd"] == pytest.approx(0.000020)
    assert priced["tokens_per_success"] == 12
    unknown = _record("x", completion_tokens=None, missing_completion_calls=1)
    assert summarize([unknown], labels=labels)["cost_per_success_usd"] is None
    incomplete = summarize([_record("x"), _record("y", outcome="failed")], labels=labels)
    assert incomplete["known_cost_usd"] == pytest.approx(0.000020)
    assert incomplete["cost_per_success_usd"] is None and incomplete["missing_rate_operations"] == 1


def test_report_cli_discards_unrelated_lines_and_never_echoes_input(tmp_path):
    path = tmp_path / "app.log"
    labels = tmp_path / "labels.json"
    lines = ["legacy sk-private", json.dumps({"event": "other", "secret": "sk-private"}),
             json.dumps(_record("x", operation_id="sk-private"))]
    path.write_text("\n".join(lines), encoding="utf-8")
    labels.write_text(json.dumps({"x": {"delivered": True, "drafts": {"1": True}, "billed_usd": 0.3}}))
    result = subprocess.run([sys.executable, "-m", "scripts.story_delivery_report", "--labels", str(labels),
                             str(path), str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "sk-private" not in result.stdout + result.stderr
    output = json.loads(result.stdout)
    assert output["operations"] == 1 and output["cost_per_success_usd"] == 0.3


def test_deferred_and_background_work_cannot_inherit_a_finished_or_concurrent_delivery(caplog):
    pending = []
    calls = []

    @observe_story_delivery("choice")
    def next_choice():
        note_draft("后续")
        calls.append(emit_model_call(CALL, "success", time.monotonic()))
        return {"story_continuation": "后续"}

    @observe_story_delivery("round")
    def generate():
        note_draft("原稿")
        pending.append(bind_current_context(next_choice))
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(bind_current_context(next_choice)).result()
        calls.append(emit_model_call(CALL, "success", time.monotonic()))
        return "原稿"

    with caplog.at_level("INFO", logger="diagnostic"):
        assert generate() == "原稿"
        pending[0]()
    rows = _deliveries(caplog)
    assert len(rows) == len({event["delivery_id"] for event in calls}) == 3
    assert all(r["first_draft_direct"] and r["model_calls"] == 1 for r in rows)


def test_production_log_round_trip_distinguishes_a_saved_story_from_a_failed_save(caplog):
    @observe_story_delivery("round")
    def generate():
        emit_model_call(CALL, "success", time.monotonic(), usage={"prompt_tokens": 9, "completion_tokens": 1})
        note_draft("已生成")
        return "已生成"

    with caplog.at_level("INFO", logger="diagnostic"):
        for actor in (1, 2):
            with diagnostic_context(user_id=actor, game_id=20, operation_id="same-operation"):
                assert generate() == "已生成"
                emit_diagnostic("story_operation", phase="delivery",
                                outcome="completed" if actor == 1 else "failed", persisted=actor == 1)
    rows = [json.loads(JsonLogFormatter().format(r)) for r in caplog.records if r.name == "diagnostic"]
    labels = {r["delivery_id"]: {"drafts": {"1": True}} for r in rows if r["event"] == "story_delivery"}
    report = summarize(rows, labels=labels)
    assert report["first_draft_return"]["rate"] == 1 and report["first_draft_delivery"]["rate"] == 0.5
    assert report["tokens_per_success"] == 20 and report["unnecessary_rewrites"] == 0
    assert report["false_rejection"]["rate"] == 0


def test_no_usage_and_an_incomplete_terminal_are_unknowns():
    generated = _record("z", model_calls=0, prompt_tokens=None, completion_tokens=None, total_tokens=None)
    report = summarize([generated, {"event": "story_operation", "operation_id": "z",
                                    "phase": "delivery", "outcome": "completed"}])
    assert report["unknown_delivery"] == report["unmetered_operations"] == 1
    assert report["tokens_per_success"] is report["known_cost_usd"] is None


def test_invalid_component_cannot_create_an_apparently_complete_total(caplog):
    @observe_story_delivery("opening")
    def generate():
        emit_model_call(CALL, "success", time.monotonic(), usage={"prompt_tokens": -1, "completion_tokens": 5})
        return "已返回"

    with caplog.at_level("INFO", logger="diagnostic"):
        generate()
    row, = _deliveries(caplog)
    assert row["missing_prompt_calls"] == row["missing_total_calls"] == 1
    assert row.get("total_tokens") is None


def test_ambiguous_terminal_cannot_confirm_delivery_and_repeat_rewrites_count_separately():
    row = _record("a", first_draft_direct=False, full_rewrites=3, rewrite_sources=[0, 1, 1])
    passed = {"event": "story_operation", "phase": "delivery", "operation_id": "a",
              "outcome": "completed", "persisted": True}
    failed = dict(passed, outcome="failed", persisted=False)
    labels = {"a": {"drafts": {"1": True}}}
    report = summarize([row, failed, passed], labels=labels)
    assert report == summarize([passed, failed, row], labels=labels)
    assert report["unknown_delivery"] == 1 and report["false_rejection"]["numerator"] == 1
    assert report["adjudicated_rewrites"] == report["unnecessary_rewrites"] == 2


@pytest.mark.parametrize("nested", [
    {"operation_id": "B", "game_id": 88, "user_id": 100},
    {"operation_id": "B"}, {"user_id": 100}, {"game_id": 88},
])
def test_nested_identity_changes_get_an_independent_scope_and_restore_outer_after_failure(caplog, nested):
    @observe_story_delivery("choice")
    def choose():
        note_draft("独立故事")
        note_action("local_edit")
        emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 25})
        raise ValueError("independent")

    @observe_story_delivery("round")
    def generate():
        note_draft("外层故事")
        emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 5})
        with diagnostic_context(**nested), pytest.raises(ValueError, match="independent"):
            choose()
        emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 7})
        return "外层故事"

    with caplog.at_level("INFO", logger="diagnostic"), diagnostic_context(operation_id="A", game_id=8, user_id=10):
        assert generate() == "外层故事"
    choice, outer = _deliveries(caplog)
    assert choice["phase"] == "choice" and choice["outcome"] == "failed"
    assert all(choice[k] == v for k, v in nested.items())
    assert choice["local_edits"] == 1 and choice["total_tokens"] == 25
    assert outer["delivery_id"] != choice["delivery_id"]
    assert outer["first_draft_direct"] and outer["local_edits"] == 0
    assert (outer["model_calls"], outer["total_tokens"], outer["operation_id"]) == (2, 12, "A")


@pytest.mark.parametrize("initial", [{}, {"user_id": 12}, {"operation_id": "generated", "game_id": 24}])
def test_filling_in_missing_identity_and_changing_attempts_remain_one_operation(caplog, initial):
    @observe_story_delivery("choice")
    def choose():
        note_draft("原稿")
        emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 25})
        return "原稿"

    @observe_story_delivery("round")
    def generate():
        with diagnostic_context(operation_id="generated", game_id=24, user_id=12, attempt_id="generated:1"):
            result = choose()
        with diagnostic_context(attempt_id="generated:2"):
            emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 12})
        return result

    with caplog.at_level("INFO", logger="diagnostic"), diagnostic_context(**initial):
        generate()
    row, = _deliveries(caplog)
    assert row["first_draft_direct"] and row["model_calls"] == 2 and row["total_tokens"] == 37


def test_truncated_rewrite_sources_cannot_certify_an_unobserved_draft():
    row = _record("x", drafts=2, full_rewrites=65, rewrite_sources=[1] * 64, first_draft_direct=False)
    report = summarize([row], labels={"x": {"drafts": {"2": True}}})
    assert report["false_rejection"] == {"numerator": 0, "denominator": 0, "rate": None}
    assert report["adjudicated_drafts"] == 0 and report["unnecessary_rewrites"] is None
    assert report["full_rewrites"] == 65


@pytest.mark.parametrize("tokens", [
    (False, 3.9, 0), (False, 3, 3), (1, 3.9, 4), (1, 3, 0), (1, 3, 5),
    (1, 3, False), (1, 3, 4.5), (-1, 3, 2), (None, 3, 2), (1, float("inf"), 1),
])
def test_invalid_or_inconsistent_usage_stays_unknown_in_collection_and_report(caplog, tokens):
    usage = dict(zip(("prompt_tokens", "completion_tokens", "total_tokens"), tokens))

    @observe_story_delivery("round")
    def generate():
        record = emit_model_call(CALL, "success", time.monotonic(), usage=usage)
        assert record["total_tokens"] is None
        return "仍然交付"

    with caplog.at_level("INFO", logger="diagnostic"):
        assert generate() == "仍然交付"
    collected, = _deliveries(caplog)
    assert collected["model_calls"] == collected["missing_total_calls"] == 1
    assert collected.get("total_tokens") is None
    label = {"delivered": True, "rates_per_million_usd": {"prompt": 1, "completion": 5}}
    for row in (collected, _record("x", **usage)):
        report = summarize([row], labels={row["delivery_id"]: label})
        assert report["total_tokens"] is report["tokens_per_success"] is None
        assert report["missing_total_calls"] == report["unmetered_operations"] == 1
        assert report["known_cost_usd"] is report["cost_per_success_usd"] is None
        assert report["unpriced_operations"] == 1


def test_partial_coverage_respects_different_subtotals_and_still_rejects_impossible_totals():
    partial = _record("x", model_calls=2, prompt_tokens=5, missing_prompt_calls=1,
                      completion_tokens=10, total_tokens=20)
    assert summarize([partial])["total_tokens"] == 20
    assert summarize([dict(partial, total_tokens=14)])["total_tokens"] is None
    only_one_total = dict(partial, total_tokens=10, missing_total_calls=1)
    assert summarize([only_one_total])["total_tokens"] == 10


def test_shared_usage_normalization_keeps_reported_cache_and_explicit_zeroes():
    from src.ai.client import AIUsage
    from src.observability.model_telemetry import normalized_token_usage

    usage = AIUsage("test", 12, 0, 12, 8, 4, False)
    assert normalized_token_usage(usage) == {
        "prompt_tokens": 12, "completion_tokens": 0, "total_tokens": 12,
        "prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 4,
    }
    assert normalized_token_usage(replace(usage, total_tokens=3)) is None
    assert normalized_token_usage({"prompt_tokens": 0}) == {"prompt_tokens": 0}
    assert normalized_token_usage(None) is None


def test_round_provider_attempts_never_cross_user_or_operation_boundaries(caplog):
    from src.ai.client import AIClient

    attempts = []

    @observe_story_delivery("round")
    def generate():
        with diagnostic_context(operation_id="outer", attempt_id="outer:1"):
            attempt = AIClient._telemetry_context(model="test", attempt=0)
            attempts.append(emit_model_call(attempt, "success", time.monotonic(), usage={"total_tokens": 12}))
        with diagnostic_context(operation_id="other", attempt_id="other:1"):
            other = AIClient._telemetry_context(model="test", attempt=0)
            unrelated = emit_model_call(other, "success", time.monotonic(), usage={"total_tokens": 25})
            assert "delivery_id" not in unrelated
        with diagnostic_context(user_id=98):
            unrelated = emit_model_call(CALL, "success", time.monotonic(), usage={"total_tokens": 25})
            assert "delivery_id" not in unrelated
        note_draft("完整故事")
        return "完整故事"

    with caplog.at_level("INFO", logger="diagnostic"), diagnostic_context(user_id=7, operation_id="outer"):
        generate()
    attempt, = attempts
    row, = _deliveries(caplog)
    assert row["first_draft_direct"]
    assert attempt["operation_id"] == row["operation_id"] == "outer"
    assert row["total_tokens"] == 12 and attempt["delivery_id"] == row["delivery_id"]


def test_truncated_source_list_still_records_a_late_first_draft_rewrite(caplog):
    @observe_story_delivery("round")
    def generate():
        for _ in range(64):
            note_action("full_rewrite")  # No complete draft yet.
        note_draft("原稿")
        note_action("full_rewrite")
        note_draft("原稿")
        return "原稿"

    with caplog.at_level("INFO", logger="diagnostic"):
        generate()
    row, = _deliveries(caplog)
    assert row["full_rewrites"] == 65 and not row["first_draft_direct"]
    report = summarize([row], labels={row["delivery_id"]: {"drafts": {"1": True}}})
    assert report["false_rejection"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
    assert report["unnecessary_rewrites"] is None


def test_explicit_legacy_failure_with_nonempty_error_text_is_not_a_delivery(caplog):
    @observe_story_delivery("regenerate")
    def regenerate(failed):
        if failed:
            note_action("failed")
            return "private regeneration error"
        note_draft("新稿")
        return "新稿"

    with caplog.at_level("INFO", logger="diagnostic"):
        assert regenerate(True) == "private regeneration error"
        assert regenerate(False) == "新稿"
    failed, success = _deliveries(caplog)
    assert failed["outcome"] == "failed" and not failed["first_draft_direct"]
    assert "private regeneration error" not in str(failed)
    assert success["outcome"] == "success" and success["first_draft_direct"]
    report = summarize([failed, success])
    assert report["generated"] == report["failed"] == 1


@pytest.mark.parametrize("positional", [False, True])
def test_explicit_round_identity_includes_prose_and_options_then_restores_parent(caplog, positional):
    from src.ai.client import AIClient
    from src.observability.request_context import current_request_context

    @observe_story_delivery("round")
    def generate(player, operation_id=None):
        with diagnostic_context(game_id=player, operation_id=operation_id, attempt_id=f"{operation_id}:1"):
            emit_model_call(AIClient._telemetry_context(model="test", attempt=0), "success", time.monotonic(),
                            usage={"total_tokens": 11})
        note_draft("首稿")
        note_action("options")
        context = AIClient._telemetry_context(model="test", attempt=0)
        assert context.operation_id == "different"
        emit_model_call(context, "success", time.monotonic(), usage={"total_tokens": 11})
        return "首稿"

    with caplog.at_level("INFO", logger="diagnostic"), diagnostic_context(
        user_id=20, game_id=11, operation_id="parent"
    ) as parent:
        if positional:
            generate(11, "different")
        else:
            generate(11, operation_id="different")
        assert current_request_context() == parent
    row, = _deliveries(caplog)
    assert (row["operation_id"], row["user_id"], row["game_id"]) == ("different", 20, 11)
    assert row["model_calls"] == 2 and row["total_tokens"] == 22 and row["first_draft_direct"]


def test_complete_rejection_set_preserves_accepted_drafts_after_source_truncation(caplog):
    @observe_story_delivery("round")
    def generate():
        note_draft("第一稿")
        for _ in range(64):
            note_action("full_rewrite")
        note_draft("第二稿")
        note_action("full_rewrite")
        note_draft("第三稿")
        return "第三稿"

    with caplog.at_level("INFO", logger="diagnostic"):
        generate()
    row, = _deliveries(caplog)
    labels = {row["delivery_id"]: {"drafts": {"2": True, "3": True}}}
    report = summarize([row], labels=labels)
    assert report["false_rejection"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert report["adjudicated_drafts"] == 2


def test_choice_aggregates_effects_and_joined_work_but_not_unrelated_calls(caplog, monkeypatch):
    from src.game.round.choice_processor import WorldModelUpdater
    from tests.test_choice_processor_contract import _make_event, _make_processor, _make_state

    attempts = []
    processor = _make_processor(player_state=_make_state(), current_event=_make_event())
    service = processor.story_service

    def metered(function):
        def invoke(*args, **kwargs):
            attempts.append(emit_model_call(CALL, "success", time.monotonic(), usage={
                "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
            }))
            return function(*args, **kwargs)
        return invoke

    for stage in ("generate_custom_choice_effects", "generate_story_continuation", "compress_and_extract"):
        monkeypatch.setattr(service, stage, metered(getattr(service, stage)))
    monkeypatch.setattr(WorldModelUpdater, "run_story_analyzer", metered(lambda *args: None))
    with caplog.at_level("INFO", logger="diagnostic"):
        processor.make_custom_choice(custom_text="沿着城墙查看情况。")
    row, = _deliveries(caplog)
    assert row["phase"] == "custom" and row["outcome"] == "success"
    assert len(attempts) == row["model_calls"] == 4 and row["total_tokens"] == 28
    assert sorted(a["delivery_call"] for a in attempts) == [1, 2, 3, 4]
    assert {a["delivery_id"] for a in attempts} == {row["delivery_id"]}
    assert "delivery_id" not in emit_model_call(CALL, "success", time.monotonic())
