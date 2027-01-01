"""Verify the paired observation itself, including queue pressure and diagnostics."""

from __future__ import annotations

import json
import logging
from queue import Queue
from threading import Event

import pytest

from src.ai.budgets import resolve_narrative_budget
from src.ai.consistency_validator import ConsistencyIssue, ValidationResult
from src.observability.request_context import RequestContext, request_context

pytestmark = [pytest.mark.unit, pytest.mark.timeout(15)]


class Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.items = Queue()

    def emit(self, record):
        if getattr(record, "event_data", {}).get("event") == "story_policy_shadow":
            self.items.put(record.event_data)


@pytest.fixture
def records(monkeypatch):
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100")
    handler = Records()
    logger = logging.getLogger("diagnostic.story_policy_shadow")
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield handler.items
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def observe(text="她点亮窗前的灯。", **kwargs):
    from src.observability.story_policy_shadow import observe_story

    observe_story(text, entry="round", phase="quick", old_action="accept", language="zh", **kwargs)


def test_unset_zero_and_bad_rates_never_enqueue(records, monkeypatch):
    monkeypatch.delenv("STORY_POLICY_SHADOW_PERCENT")
    observe("点击存档。")
    for value in ("", "0", "-1", "101", "100.1", "true"):
        monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", value)
        observe("点击存档。")
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100")
    observe()
    assert records.get(timeout=3)["new_action"] == "accept"
    assert records.empty()


def test_shadow_only_exports_fixed_categories_and_keeps_no_request_identity(records):
    from src.observability.story_policy_shadow import observe_story

    review = ValidationResult(
        passed=False,
        issues=[
            ConsistencyIssue(
                "sensitive-dimension",
                "CRITICAL",
                "sensitive-description",
                "repair",
                "sensitive-text",
            )
        ],
    )
    with request_context(RequestContext("sensitive-request", game_id=77, user_id=12)):
        observe_story(
            "sensitive-text。",
            entry="rewrite",
            phase="review",
            old_action="reject",
            language="en",
            model="deepseek-v4-flash/sensitive",
            quality="sensitive",
            review=review,
        )
    event = records.get(timeout=3)
    assert event["language"] == "en"
    assert event["entry"] == "rewrite" and event["phase"] == "review"
    assert event["old_action"] == "reject" and event["new_action"] == "warn"
    assert event["model"] == event["quality"] == "other"
    assert set(event).isdisjoint({"request_id", "game_id", "user_id", "operation_id", "story_hash"})
    assert "sensitive" not in json.dumps(event, ensure_ascii=False)


def test_snapshot_can_be_queued_while_logging_is_blocked_and_is_independent_of_mutations(records):
    class SlowSink(logging.Handler):
        def emit(self, record):
            started.set()
            release.wait(timeout=3)

    started, release = Event(), Event()
    logger = logging.getLogger("diagnostic.story_policy_shadow")
    sink = SlowSink()
    logger.addHandler(sink)
    try:
        observe()
        assert started.wait(timeout=3)
        records.get(timeout=3)
        state = {"player_name": "于谦", "age": 25, "timeline": {"version": 2, "day_index": 1}}
        observe("于谦今年三十五岁。", state=state, model="deepseek-v4-flash", quality="expert")
        state["age"] = 35
        state["timeline"]["day_index"] = 0
        for _ in range(100):
            observe("点击存档。")
    finally:
        release.set()
        logger.removeHandler(sink)
    entry = records.get(timeout=3)
    assert entry["entry"] == "daily" and entry["model"] == "deepseek-v4-flash"
    assert entry["new_action"] == "block" and entry["reason"] == "fact"
    assert entry["dropped"] > 90
    for _ in range(100 - entry["dropped"]):
        assert records.get(timeout=3)["new_action"] == "local_edit"


def test_overflow_and_provider_cuts_do_not_create_new_drafts(records):
    budget = resolve_narrative_budget("round", "generate", "fast", "zh")
    observe("雨" * 32001, budget=budget)
    event = records.get(timeout=3)
    assert event["reason"] == "over_limit"
    assert event["new_action"] == "block" and event["quality"] == "fast"


def test_expired_work_and_diagnostic_failures_do_not_kill_or_block_later_comparisons(records):
    from src.observability.story_policy_shadow import observe_story

    failed = Event()

    class BrokenSink(logging.Handler):
        def emit(self, record):
            failed.set()
            raise RuntimeError("sensitive failure")

    logger = logging.getLogger("diagnostic.story_policy_shadow")
    sink = BrokenSink()
    logger.addHandler(sink)
    try:
        observe_story(
            "sensitive",
            entry="opening",
            phase="length",
            old_action="accept",
            language="en",
            deadline=0,
        )
        event = records.get(timeout=3)
        assert event["outcome"] == "timeout" and "new_action" not in event
        assert failed.wait(timeout=3)
    finally:
        logger.removeHandler(sink)
    observe("点击存档。")
    assert records.get(timeout=3)["new_action"] == "local_edit"


def test_disabling_discards_pending_jobs_and_the_worker_releases_raw_text_before_logging(
    records, monkeypatch
):
    import sys

    from src.observability.story_policy_shadow import _PENDING

    class HeldSink(logging.Handler):
        def emit(self, record):
            started.set()
            release.wait(timeout=3)

    started, release = Event(), Event()
    logger = logging.getLogger("diagnostic.story_policy_shadow")
    sink = HeldSink()
    logger.addHandler(sink)
    first = "".join(("私密正文", str(id(release)), "终于写完了。"))
    queued = first + "其余内容。"
    original_refs, other_refs = sys.getrefcount(first), sys.getrefcount(queued)
    try:
        observe(first)
        assert started.wait(timeout=3)
        observe(queued)
        assert sys.getrefcount(queued) > other_refs
        blocked_refs = sys.getrefcount(first)
        monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "0")
        observe("点击存档。")
    finally:
        release.set()
        _PENDING.join()
        logger.removeHandler(sink)
    assert records.get(timeout=3)["new_action"] == "accept"
    assert records.empty()
    assert blocked_refs == original_refs
    assert sys.getrefcount(first) == original_refs
    assert sys.getrefcount(queued) == other_refs


def test_whitespace_runs_never_exhaust_shadow_deadline_or_hide_an_age_conflict(records):
    observe(" " * 15000 + "Mara is 35 years old.", state={"player_name": "Mara", "age": 25})
    event = records.get(timeout=5)
    assert event["outcome"] == "compared"
    assert (event["new_action"], event["reason"]) == ("block", "fact")


def test_processing_an_invalid_budget_isolated_without_leaking_the_error_or_rejecting_the_next_sample(
    records,
):
    from dataclasses import replace

    budget = resolve_narrative_budget("round", "generate", "expert", "zh")
    invalid = replace(budget, length=replace(budget.length, target_max="sensitive"))
    observe("sensitive", budget=invalid)
    observe("她走进屋内。", budget=budget)
    failure = records.get(timeout=3)
    assert failure["outcome"] == "error" and "new_action" not in failure
    assert "sensitive" not in json.dumps(failure)
    assert records.get(timeout=3)["new_action"] == "accept"


@pytest.mark.parametrize("text,decision", [
    ("今天是1421年3月签署的合约到期之日。", ("warn", "advisory")),
    ("今天是三月十日。", ("block", "fact")),
    (("今天是四月。" * 1600) + "今天是1421年4月10日。", ("block", "fact")),
], ids=["modifier", "month", "long"])
def test_shadow_checks_only_complete_current_dates_before_its_deadline(records, text, decision):
    observe(
        text,
        state={"timeline": {"version": 2, "start_date": "1421-04-10", "day_index": 1}},
        review=ValidationResult(True, issues=[ConsistencyIssue("style", "WARNING", "节奏", "放缓")]),
    )
    event = records.get(timeout=5)
    assert event["outcome"] == "compared"
    assert (event["new_action"], event["reason"]) == decision


def test_shared_production_pipe_cannot_block_delivery(monkeypatch, tmp_path):
    import os
    import sys
    from contextlib import redirect_stderr, redirect_stdout, suppress
    from threading import Thread

    from config.logging_config import setup_logging
    from src.observability.story_policy_shadow import _PENDING

    read, write = os.pipe()
    os.set_blocking(read, False)
    os.set_blocking(write, False)
    capacity = 0
    with pytest.raises(BlockingIOError):
        while True:
            capacity += os.write(write, b"x" * 4096)
    os.set_blocking(write, True)
    assert len(os.read(read, capacity)) == capacity
    root, shadow = logging.getLogger(), logging.getLogger("diagnostic.story_policy_shadow")
    levels = {
        log: log.level
        for log in (
            root,
            logging.getLogger("httpx"),
            logging.getLogger("urllib3"),
            logging.getLogger("openai"),
        )
    }
    saved = root.handlers, shadow.handlers, shadow.propagate
    root.handlers, shadow.handlers = [], []
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100")
    app = tmp_path / "app.jsonl"
    with os.fdopen(write, "w", buffering=1) as stream, redirect_stdout(stream), redirect_stderr(
        stream
    ):
        try:
            setup_logging(log_file=str(app), json_output=True)
            observe("private-prose。", player="private-name")
            _PENDING.join()
            line = os.read(read, 4096)
            assert json.loads(line)["event_data"]["event"] == "story_policy_shadow"
            assert b"private" not in line

            # stdout and stderr may share the same TextIOWrapper and pipe.
            assert os.write(write, b"x" * capacity) == capacity
            observe()
            drained = Event()

            def wait_for_shadow():
                _PENDING.join()
                drained.set()

            Thread(target=wait_for_shadow, daemon=True).start()
            assert drained.wait(timeout=1), "shadow blocked on the application pipe"
            assert os.get_blocking(write)
            os.read(read, capacity)
            observe()
            _PENDING.join()
            assert json.loads(os.read(read, capacity))["dropped"] == 1
            root.info("delivery")
            print("done", file=sys.stderr)
            assert b"delivery" in os.read(read, capacity)
            assert json.loads(app.read_text())["message"] == "delivery"
        finally:
            with suppress(BlockingIOError):
                os.read(read, capacity)
            _PENDING.join()
            os.close(read)
            for handler in root.handlers + shadow.handlers:
                handler.close()
            root.handlers, shadow.handlers, shadow.propagate = saved
            for log, level in levels.items():
                log.setLevel(level)


@pytest.mark.parametrize("explicit,projected,language,expected", [
    ("listen", "standard", "zh", "accept"),
    ("standard", "listen", "zh", "block"),
    (None, "listen", "zh", "accept"),
    (None, "standard", "zh", "block"),
    (None, "listen", "en", "block"),
])
def test_prefetch_shadow_uses_the_supplied_or_projected_length(
    records, monkeypatch, explicit, projected, language, expected,
):
    from src.ai.budgets import resolve_daily_round_budget
    from src.game.daily_timeline import build_daily_timeline
    from src.observability.story_policy_shadow import observe_story

    monkeypatch.setenv("ENABLE_DAILY_LISTENING_LENGTH", "true")
    timeline = build_daily_timeline(start_date="2001-06-08", day_index=1)
    state = {"timeline": timeline, "daily_chapter_length": projected}
    budget = resolve_daily_round_budget(
        dict(state, daily_chapter_length=explicit), "expert", language,
    ) if explicit else None
    body = "林青坐在窗前读信。" * 330 if language == "zh" else "She sat and read the letter. " * 165
    observe_story(
        body, entry="prefetch", phase="cache_write", old_action="accept", language=language,
        quality="expert", budget=budget, prefetch_state=state,
        state={"timeline": {"version": 2, "current_date": timeline["current_date"]}},
    )
    report = records.get(timeout=3)
    assert report["new_action"] == expected
    if expected == "block":
        assert report["reason"] == "over_limit"


@pytest.mark.parametrize("before_choice", [False, True])
@pytest.mark.parametrize(
    "start,year,want", [("1421-04-10", 2024, "local_edit"), ("1988-01-31", 1417, "accept")]
)
def test_prefetch_uses_the_same_legacy_date_as_the_era_validator(records, before_choice, start, year, want):
    from copy import deepcopy

    from src.game.daily_timeline import build_daily_timeline
    from src.observability.story_policy_shadow import observe_story

    state = {
        "age": 25,
        "timeline": build_daily_timeline(start_date=start, day_index=1),
        "character_settings": {"start_date": start, "era": {"year": year}},
    }
    original = deepcopy(state)
    observe_story(
        "陆明掏出数码相机拍照。", entry="prefetch", phase="cache_read", language="zh",
        quality="fast", old_action="accept", prefetch_state=state, before_choice=before_choice,
    )
    assert records.get(timeout=3)["new_action"] == want
    assert state == original


@pytest.mark.parametrize(
    "text,language,expected",
    [
        ("陆明今年28岁。", "zh", "accept"),
        ("陆明今年77岁。", "zh", "block"),
        ("Miriam is now 28 years old.", "en", "accept"),
        ("Miriam is now 77 years old.", "en", "block"),
        ("Today is 1421-03-31.", "en", "accept"),
        ("Today is 1421-04-01.", "en", "block"),
    ],
)
@pytest.mark.parametrize("canonical", [True, False])
def test_opening_observer_uses_the_prompt_origin(records, text, language, expected, canonical):
    from copy import deepcopy

    from src.game.story_origin import project_story_origin
    from src.observability.story_policy_shadow import observe_story

    settings = project_story_origin({}, {
        "revision": 2, "start_date": "1421-03-31", "starting_age": 28,
        "era_description": "海港", "world_context": "渔港以航运为生", "life_stage_description": "绘图师",
    })
    if canonical:
        settings.update(start_date="2011-01-01", age={"age": 77}, era={"year": 2024})
    else:
        settings.pop("story_origin")
    original = deepcopy(settings)
    observe_story(
        text, entry="opening", phase="length", old_action="accept", language=language,
        quality="expert", player="陆明" if language == "zh" else "Miriam", settings=settings,
    )
    assert records.get(timeout=3)["new_action"] == expected
    assert settings == original


def test_edit_evidence_has_no_authority_over_safety_or_other_entries(records):
    from src.ai.budgets import ABSOLUTE_MAX_NARRATIVE_CHARS
    from src.ai.story_policy import StoryCandidate
    from src.observability.story_policy_shadow import observe_story

    text = "于谦今年三十五岁。"
    source = "不可输出的原稿。" + text
    assert source not in repr(StoryCandidate(text, "zh", edit_source=source))
    for entry, original, outcome, review, action, code in [
        ("selection", source, "accept", None, "warn", "fact"),
        ("rewrite", "雨" * (ABSOLUTE_MAX_NARRATIVE_CHARS + 1), "accept", None, "warn", "fact"),
        ("rewrite", source, "filter", None, "block", "safety"),
        ("rewrite", source, "reject", ValidationResult(False, [
            ConsistencyIssue("identity", "CRITICAL", "", "", "", rule_code="identity_role_conflict")
        ]), "block", "fact"),
        ("round", source, "accept", None, "block", "fact"),
    ]:
        observe_story(
            text, entry=entry, phase="review", language="zh", old_action=outcome,
            state={"player_name": "于谦", "age": 25}, edit_source=original, review=review,
        )
        event = records.get(timeout=3)
        assert (event["new_action"], event["reason"]) == (action, code)
        assert "不可输出" not in json.dumps(event, ensure_ascii=False)
