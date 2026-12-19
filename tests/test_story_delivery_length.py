"""The prompt, provider response, public stream and delivered story share one ceiling."""

import json
from unittest.mock import MagicMock

import pytest

from config.feature_flags import reset_features, set_feature
from config.prompts.story_prompts import get_round_event_prompt, get_story_only_prompt
from src.ai.story_exceptions import StoryGenerationFailure
from src.ai.story_generator import StoryGenerator
from src.game.daily_timeline import build_daily_timeline
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from tests.story_provider import provider

pytestmark = pytest.mark.unit

_OPTIONS = {
    "options": [
        {"text": "Read the sealed letter", "effects": {"mood": 1}, "likely_choice": True},
        {"text": "Check the observatory door", "effects": {"energy": -1}},
        {"text": "Look through the telescope", "effects": {"knowledge": 1}},
    ]
}
_TIMELINE = build_daily_timeline(start_date="2026-09-10", day_index=1)


@pytest.fixture(autouse=True)
def production_settings(monkeypatch):
    reset_features()
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "false")
    set_feature("truncation_recovery", True)
    yield
    reset_features()


@pytest.mark.parametrize(
    "quality,language,expected,legacy",
    [
        ("fast", "en", "250-450 words", "350-600 words"),
        ("expert", "en", "500-900 words", "800-1200 words"),
        ("master", "en", "800-1400 words", "1500-2000 words"),
        ("fast", "zh", "400-700字", "350-600字"),
        ("expert", "zh", "800-1400字", "800-1200字"),
        ("master", "zh", "1200-2200字", "1500-2000字"),
    ],
)
def test_daily_writer_gets_the_actual_delivery_limits_even_with_legacy_prompts(
    quality, language, expected, legacy
):
    state = {"timeline": _TIMELINE, "week": 0, "current_round": 0}
    for prompt in (
        get_round_event_prompt(state, language, 0, "", {}, quality_level=quality),
        get_story_only_prompt(state, language, character_settings={}, quality_level=quality),
    ):
        assert expected in prompt
        assert legacy not in prompt


def _daily(gen, language, chunks, *, quality="expert", legacy_entry=False):
    gen.story_gen = StoryGenerator(gen.ai_client, quality)
    kwargs = dict(
        player_state={"timeline": _TIMELINE, "timeline_version": 2, "week": 0},
        language=language,
        stream_callback=chunks.append,
        character_settings={},
    )
    if legacy_entry:
        return gen.generate_event(**kwargs)
    return gen.generate_round_event(**kwargs, round_number=0, round_context="")


@pytest.mark.parametrize("legacy_entry", [False, True])
@pytest.mark.parametrize(
    "language,long_draft,exact",
    [
        ("en", "Rain fell. " * 474, "The door stayed locked. " * 224 + "She checked the seal."),
        ("zh", "林岚。" * 790 + "她笑了。", "林岚查看门锁。" * 199 + "她留下了信件。"),
    ],
    ids=["948-words", "2374-characters"],
)
def test_only_in_range_story_reaches_options_and_stream(language, long_draft, exact, legacy_entry):
    chunks = []
    with provider(
        (long_draft, "stop"), (exact, "stop"), (json.dumps(_OPTIONS), "stop")
    ) as (gen, requests, _):
        event = _daily(gen, language, chunks, legacy_entry=legacy_entry)
    assert event.event_description == exact
    assert chunks == [exact]
    assert event.delivery_notice is None and len(event.options) == 3
    assert len(requests) == 3
    prompt = requests[1][0]["messages"][-1]["content"]
    assert ("2374" if language == "zh" else "948") in prompt
    assert ("1400" if language == "zh" else "900") in prompt
    assert exact.strip() in requests[2][0]["messages"][-1]["content"]


def test_daily_english_landing_no_longer_triggers_a_second_draft():
    story = "Halfway up the first turn she found a tread. " + "The bolt held. " * 200
    chunks = []
    with provider((story, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert event.event_description == story.strip()
    assert len(requests) == 2 and chunks == [story.strip()]


def test_double_cut_and_length_repair_share_the_same_prose_budget():
    chunks = []
    exact = "Rain fell. " * 300 + "She stopped."
    with provider(
        ("Rain fell. " * 300, "length"),
        ("Wind rose. " * 150, "length"),
        ("Enough.", "stop"),
        (exact, "stop"),
        (json.dumps(_OPTIONS), "stop"),
    ) as (gen, requests, events):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [exact]
    assert len(requests) == 5
    assert [e["continuation_index"] for e in events[:4]] == [0, 1, 2, 0]
    assert "901" in requests[3][0]["messages"][-1]["content"]


def test_no_over_limit_fallback_when_fast_prose_allowance_is_gone():
    chunks = []
    with provider(("Rain fell. " * 226, "stop"), ("Too long. " * 226, "stop")) as (
        gen, requests, events,
    ):
        with pytest.raises(StoryGenerationFailure) as failure:
            _daily(gen, "en", chunks, quality="fast")
    assert len(requests) == len(events) == failure.value.attempts_used == 2
    assert "story_too_long" in str(failure.value)
    assert not chunks


def test_scheduled_daily_event_retries_overlong_prose_before_publishing_choices():
    state = PlayerState(
        player_name="Mara", timeline=_TIMELINE.copy(), timeline_version=2, age=25
    )
    chunks = []
    exact = "Mara checked the seal. " * 200 + "The bolt held."
    responses = [
        (json.dumps({"event_description": story, **_OPTIONS}), "stop")
        for story in ("Mara waited. " * 451, exact)
    ]
    with provider(*responses) as (gen, requests, _):
        engine = RoundEventGenerator(
            lambda: state, gen, lambda: "en", MagicMock(), MagicMock(), MagicMock()
        )
        event = engine._generate_scheduled_event(
            [{"description": "Check the seal", "parties": ["Mara"]}],
            state,
            stream_callback=chunks.append,
        )
    assert event.event_description == exact and len(event.options) == 3
    assert chunks == [exact]
    assert len(requests) == 2
    assert "500-900 words" in requests[0][0]["messages"][-1]["content"]
    assert "902" in requests[1][0]["messages"][-1]["content"]
