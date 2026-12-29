"""Loopback-only service regression matrix. Uses the existing repository HTTP fixture."""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import CancelledError
from pathlib import Path

import pytest

from src.ai.cache import EventCache
from src.ai.generator import EventGenerator
from src.ai.story_exceptions import StoryContinuationFailure, StoryGenerationFailure
from src.game.daily_timeline import build_daily_timeline, is_daily_timeline
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from src.game.story_service import StoryService
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint

pytestmark = pytest.mark.integration
STORY = (
    "于谦推开北城门的木窗，重新展开那幅旧舆图。云层压得很低，巷口响起急促的脚步声。"
    "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
    "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
)
OPTIONS = {
    "options": [
        {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "持剑下楼查看", "effects": {"energy": -1}},
        {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
    ]
}


@pytest.fixture(autouse=True)
def legacy_settings():
    values = {"ENABLE_SOFT_NARRATIVE_LENGTHS": "true", "ENABLE_UNIFIED_NARRATIVE_BUDGETS": "false"}
    prior = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def setup_story(endpoint: Endpoint, quality: str, daily: bool = True):
    # Select the requested format directly. Loading an old saved dictionary
    # can silently promote the weekly case when daily migration is enabled.
    state = PlayerState(
        player_name="于谦", week=5, age=25,
        character_settings={"name": "于谦", "era": {"year": 1421}, "age": {"age": 25}},
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    assert is_daily_timeline(state.to_dict()) is daily
    gen = EventGenerator(api_key="test-only", quality_level=quality, use_cache=False)
    gen.ai_client.require_openai_client().close()
    gen.ai_client.client = endpoint.client.require_openai_client()
    return gen, state


def run_story(gen, state, surface, streamed=None):
    args = {
        "language": "en" if surface == "english" else "zh",
        "character_settings": state.character_settings,
    }
    if surface == "legacy":
        return gen.generate_event(state.to_dict(), stream_callback=streamed, **args)
    if surface == "custom":
        return StoryService(gen, "zh").generate_custom_choice_result(
            "于谦又回到城楼。",
            "去见知府。",
            current_state=state.to_dict(),
            character_settings=state.character_settings,
        )
    if surface == "scheduled":
        return RoundEventGenerator(
            lambda: state, gen, lambda: "zh", None, None, None
        )._generate_scheduled_event([{"description": "查看城防", "parties": ["于谦"]}], state)
    return gen.generate_round_event(
        state.to_dict(), round_number=1, round_context="", stream_callback=streamed, **args
    )


@pytest.mark.parametrize(
    "surface,quality",
    [
        ("daily", "fast"),
        ("daily", "expert"),
        ("daily", "master"),
        ("weekly", "expert"),
        ("english", "expert"),
        ("legacy", "expert"),
        ("custom", "expert"),
        ("scheduled", "expert"),
    ],
)
@pytest.mark.parametrize(
    "reply,expected",
    [
        pytest.param(Reply(400, "non-public-test"), 1, id="permanent"),
        pytest.param(
            Reply(400, "Invalid max_tokens value", should_retry="false"), 1, id="reduction-opt-out"
        ),
        pytest.param(Reply(401, "non-public-test"), 1, id="unauthorized"),
        pytest.param(Reply(429, "non-public-test", should_retry="false"), 1, id="opt-out"),
        pytest.param(Reply(503, "non-public-test", should_retry="false"), 1, id="outage-opt-out"),
        pytest.param(Reply(429, "non-public-test", retry_ms=90000), 1, id="lengthy-backoff"),
        pytest.param(Reply(429, "non-public-test", retry_ms=3), 3, id="transport-exhausted"),
    ],
)
def test_stop_after_transport_finishes(
    endpoint: Endpoint, surface: str, quality: str, reply: Reply, expected: int
):
    """Transport errors cannot be improved by asking the writer to rewrite."""
    endpoint.replies.extend([reply] * 16)
    gen, state = setup_story(endpoint, quality, surface not in ("weekly", "legacy"))
    visible = []
    app_error = {"legacy": ValueError, "custom": StoryContinuationFailure}.get(
        surface, StoryGenerationFailure
    )
    with pytest.raises(app_error) as exc:
        run_story(gen, state, surface, visible.append)
    limit = min(2, expected) if quality == "fast" else expected
    sent = len(endpoint.requests)
    assert sent == limit
    assert len([e for e in endpoint.events if e["phase"] == "provider"]) == limit
    assert not visible
    assert "non-public-test" not in str(exc.value) + json.dumps(endpoint.events + endpoint.requests)


@pytest.mark.parametrize(
    "case", ["clean", "transient", "blank", "cut", "options", "options-refused"]
)
def test_keep_text_and_option_retries_distinct(endpoint: Endpoint, case: str):
    gen, state = setup_story(endpoint, "expert")
    replies = {
        "clean": [Reply(text=STORY)],
        "transient": [Reply(503), Reply(text=STORY)],
        "blank": [Reply(text=""), Reply(text=STORY)],
        "cut": [Reply(text=STORY[:-8], finish="length"), Reply(text=STORY[-8:])],
        "options": [Reply(text=STORY), Reply(text='{"options":[]}')],
        "options-refused": [Reply(text=STORY), Reply(400)],
    }[case]
    replies.insert(1 if case.startswith("options") else len(replies), Reply(text='{"issues":[]}'))
    if case != "options-refused":
        replies.append(Reply(text=json.dumps(OPTIONS)))
    endpoint.replies.extend(replies)
    visible = []
    event = run_story(gen, state, "daily", visible.append)
    assert event.event_description == "".join(visible) == STORY
    assert len(event.options) == 3
    assert len(endpoint.requests) == len(replies)
    provider = [e for e in endpoint.events if e["phase"] == "provider"]
    assert len(provider) == len(endpoint.requests)
    if case != "options-refused":
        assert [o.text for o in event.options] == [o["text"] for o in OPTIONS["options"]]


@pytest.mark.parametrize("surface", ["daily", "weekly"])
@pytest.mark.parametrize("length", [1000, 1329, 1401])
def test_option_refusal_keeps_the_selected_prose(
    endpoint: Endpoint, surface: str, length: int
) -> None:
    from tests.test_soft_narrative_length_recovery import _story_with_length

    gen, state = setup_story(endpoint, "expert", daily=surface == "daily")
    state.player_name = "林岚"
    state.character_settings = {"name": "林岚", "era": {"year": 2026}}
    if surface == "daily":
        state.timeline = build_daily_timeline(start_date="2026-04-10", day_index=1)
    initial = _story_with_length(length)
    revised = _story_with_length(900).replace("林岚", "周宁", 1)
    needs_repair = surface == "daily" and length > 1400
    accepted = revised if needs_repair else initial
    replies = [Reply(text=initial)]
    if needs_repair:
        replies.append(Reply(text=revised))
    categories = ["prose"] * len(replies)
    if surface == "daily":
        replies.append(Reply(text='{"issues":[]}'))
        categories.append("validation")
    replies.append(Reply(429, should_retry="false"))
    categories.append("option")
    endpoint.replies.extend(replies)
    visible = []
    event = run_story(gen, state, surface, visible.append)
    assert visible == [accepted] == [event.event_description]
    assert len(event.options) == 3
    assert len(endpoint.requests) == len(replies)
    assert [e["budget_category"] for e in endpoint.events] == categories
    assert not endpoint.replies
    assert accepted[:28] in json.dumps(endpoint.requests[-1]["messages"], ensure_ascii=False)


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("before, after", [(1000, 900), (1329, 900), (900, 1329)])
def test_latest_qualified_draft_survives_a_later_option_refusal(
    endpoint: Endpoint, daily: bool, before: int, after: int
) -> None:
    from tests.test_soft_narrative_length_recovery import _story_with_length

    gen, state = setup_story(endpoint, "expert", daily=daily)
    state.player_name = "林岚"
    state.character_settings = {"name": "林岚", "era": {"year": 2026}}
    if daily:
        state.timeline = build_daily_timeline(start_date="2026-04-10", day_index=1)
    initial = _story_with_length(before)
    revised = _story_with_length(after).replace("林岚", "周宁", 1)
    # Both drafts are valid. The first option set has an out-of-range effect.
    options = [
        {"text": "细读合作条款", "likely_choice": True, "effects": {"mood": 50}},
        {"text": "请伙伴一起把关", "effects": {"energy": 2}},
        {"text": "先锁定关键风险", "effects": {"knowledge": 1}},
    ]
    checks = [Reply(text='{"issues":[]}')] if daily else []
    endpoint.replies.extend([
        Reply(text=initial), *checks, Reply(text=json.dumps({"options": options})),
        Reply(text=revised), *checks, Reply(429, should_retry="false"),
    ])
    visible = []
    event = run_story(gen, state, "daily" if daily else "weekly", visible.append)
    assert visible == [revised] == [event.event_description]
    assert len(event.options) == 3
    cycle = ["prose", "validation", "option"] if daily else ["prose", "option"]
    assert [e["budget_category"] for e in endpoint.events] == cycle * 2
    for pos, draft in [(len(cycle) - 1, initial), (-1, revised)]:
        assert draft[:28] in json.dumps(endpoint.requests[pos]["messages"], ensure_ascii=False)


def test_do_not_undo_reduced_max_tokens_400(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "master", False)
    endpoint.replies.extend(
        [Reply(400, "Invalid max_tokens value"), Reply(text=STORY), Reply(text=json.dumps(OPTIONS))]
    )
    event = run_story(gen, state, "legacy")
    assert event.event_description == STORY
    assert [r["max_tokens"] for r in endpoint.requests[:2]] == [8192, 8000]
    assert len(endpoint.requests) == 3


def test_keep_custom_invalid_json_retry(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend(
        [Reply(text="incomplete"), Reply(text=json.dumps({"story_continuation": STORY}))]
    )
    result = run_story(gen, state, "custom")
    assert result["story_continuation"] == STORY
    assert len(endpoint.requests) == 2


def test_do_not_publish_after_exhausted_review(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend([Reply(text=STORY), Reply(503), Reply(503), Reply(text=STORY)])
    visible = []
    with pytest.raises(StoryGenerationFailure):
        run_story(gen, state, "daily", visible.append)
    assert not visible
    assert [e["budget_category"] for e in endpoint.events] == ["prose", "validation", "validation"]


def test_keep_explicit_attempt_limit_after_reduction(endpoint: Endpoint):
    endpoint.replies.extend([Reply(400, "Invalid max_tokens value"), Reply(text=STORY)])
    with pytest.raises(ValueError):
        endpoint.client.call_with_retry("system", "user", retry_count=1, max_tokens=8192)
    assert [r["max_tokens"] for r in endpoint.requests] == [8192]


def test_preserve_timeout_fence_for_long_delay(endpoint: Endpoint):
    from src.ai.budgets import GenerationDeadlineExceeded
    from tests.test_provider_attempts import tracker_for

    tracker = tracker_for(total_deadline_seconds=0.15)
    endpoint.replies.extend([Reply(429, retry_ms=500), Reply(text=STORY)])
    with pytest.raises(GenerationDeadlineExceeded):
        endpoint.client.call("system", "user", generation_tracker=tracker)
    assert len(endpoint.requests) == tracker.total_calls == 1


def test_weekly_scheduled_keeps_compatibility_fallback(endpoint: Endpoint):
    gen, state = setup_story(endpoint, "expert", False)
    endpoint.replies.append(Reply(400, "non-public-test"))
    event = run_story(gen, state, "scheduled")
    assert event is not None and event.event_description and len(event.options) == 3
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("case", ["refused", "rate_limited", "invalid", "success"])
def test_effect_retries_stop_on_transport_errors_but_keep_content_repair(
    endpoint: Endpoint, case: str, language: str
):
    gen, state = setup_story(endpoint, "expert")
    valid = {"energy": 1, "mood": -1, "knowledge": 2}
    complete = Reply(text=json.dumps(valid))
    failed = {
        "refused": Reply(400, "not-for-user"),
        "rate_limited": Reply(429, "not-for-user", should_retry="false"),
        "invalid": Reply(text='{"energy": true}'),
        "success": complete,
    }
    endpoint.replies.extend([failed[case], complete])
    service = StoryService(gen, language)
    args = (
        ("城门开了。", "登上城楼。")
        if language == "zh"
        else ("The gate opened.", "Climb the tower.")
    )
    if case in ("invalid", "success"):
        assert service.generate_custom_choice_effects(*args) == valid
    else:
        with pytest.raises(StoryContinuationFailure) as exc:
            service.generate_custom_choice_effects(*args)
        assert "not-for-user" not in str(exc.value)
    assert len(endpoint.requests) == (2 if case == "invalid" else 1)
    assert len([e for e in endpoint.events if e["phase"] == "provider"]) == len(endpoint.requests)


@pytest.mark.parametrize("surface", ["legacy", "daily"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError,
        ValueError,
        RuntimeError,
        BrokenPipeError,
        StopIteration,
        pytest.param(CancelledError, id="worker-cancelled"),
        pytest.param(asyncio.CancelledError, id="async-cancelled"),
    ],
)
def test_delivery_failure_cannot_reopen_story_or_option_selection(
    endpoint: Endpoint,
    tmp_path: Path,
    surface: str,
    error: type[BaseException],
) -> None:
    gen, state = setup_story(endpoint, "expert", daily=surface == "daily")
    if surface == "legacy":
        gen.cache = EventCache(cache_dir=tmp_path)
    # A working second draft makes an accidental retry observable, even if
    # the recipient would accept a second notification.
    for text in (STORY, STORY.replace("旧舆图", "新舆图")):
        endpoint.replies.append(Reply(text=text))
        if surface == "daily":
            endpoint.replies.append(Reply(text='{"issues":[]}'))
        endpoint.replies.append(Reply(text=json.dumps(OPTIONS)))
    expected_calls = 3 if surface == "daily" else 2
    visible = []
    failure = error("subscriber stopped")

    def receive(text: str) -> None:
        visible.append((text, len(endpoint.requests)))
        if len(visible) == 1:
            raise failure

    with pytest.raises(error) as raised:
        run_story(gen, state, surface, receive)
    assert raised.value is failure
    assert visible == [(STORY, expected_calls)]
    assert len(endpoint.requests) == expected_calls
    if gen.cache is not None:
        assert gen.cache.get(state.to_dict(), "zh") is None


def test_legacy_cache_contains_the_event_delivered_with_its_original_options(
    endpoint: Endpoint,
    tmp_path: Path,
) -> None:
    gen, state = setup_story(endpoint, "expert", daily=False)
    gen.cache = EventCache(cache_dir=tmp_path)
    endpoint.replies.extend([Reply(text=STORY), Reply(text=json.dumps(OPTIONS))])
    visible = []
    event = run_story(gen, state, "legacy", visible.append)
    assert visible == [event.event_description] == [STORY]
    assert [option.text for option in event.options] == [
        option["text"] for option in OPTIONS["options"]
    ]
    assert sum(option.likely_choice for option in event.options) == 1
    cached = gen.cache.get(state.to_dict(), "zh")
    assert cached is not None and cached.event_description == event.event_description
    assert [(option.text, option.effects) for option in cached.options] == [
        (option.text, option.effects) for option in event.options
    ]
    assert len(endpoint.requests) == 2


def test_delivery_timeout_after_local_options_cannot_reselect_the_story(endpoint: Endpoint) -> None:
    gen, state = setup_story(endpoint, "expert")
    endpoint.replies.extend([Reply(text=STORY), Reply(text='{"issues":[]}'), Reply(400)])
    visible = []
    failure = TimeoutError("reader disconnected")

    def receive(text: str) -> None:
        visible.append(text)
        raise failure

    with pytest.raises(TimeoutError) as raised:
        run_story(gen, state, "daily", receive)
    assert raised.value is failure
    assert visible == [STORY]
    assert len(endpoint.requests) == 3
