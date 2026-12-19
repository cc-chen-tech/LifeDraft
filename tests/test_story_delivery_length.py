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
    with provider((long_draft, "stop"), (exact, "stop"), (json.dumps(_OPTIONS), "stop")) as (
        gen,
        requests,
        _,
    ):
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
        gen,
        requests,
        events,
    ):
        with pytest.raises(StoryGenerationFailure) as failure:
            _daily(gen, "en", chunks, quality="fast")
    assert len(requests) == len(events) == failure.value.attempts_used == 2
    assert "story_too_long" in str(failure.value)
    assert not chunks


def test_scheduled_daily_event_retries_overlong_prose_before_publishing_choices():
    state = PlayerState(player_name="Mara", timeline=_TIMELINE.copy(), timeline_version=2, age=25)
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


@pytest.mark.parametrize(
    "unified,language,limit",
    [(False, "en", 800), (False, "zh", 800), (True, "en", 450), (True, "zh", 700)],
)
@pytest.mark.parametrize("custom", [False, True])
def test_choice_length_is_measured_on_prose_alone_and_uses_the_revised_result(
    unified, language, limit, custom
):
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", unified)
    story = ("林岚说话。" if language == "zh" else "Mara watched the rain fall. ") * (limit // 5)
    story = story.rstrip()
    oversized = ("雨" if language == "zh" else "Rain. ") + story
    chunks = []
    if custom:
        invalid = {"story_continuation": oversized, "effects": {"mood": -1}}
        fixed = {"story_continuation": story, "effects": {"mood": 1}}
        replies = (json.dumps(invalid), json.dumps(fixed))
    else:
        replies = (oversized, story)
    with provider(*[(reply, "stop") for reply in replies]) as (gen, requests, _):
        service = StoryService(gen, language=language)
        if custom:
            result = service.generate_custom_choice_result("Rain.", "Wait.", {})
            assert result == fixed
        else:
            result = service.generate_story_continuation(
                "Rain.", "Wait.", {}, stream_callback=chunks.append
            )
            assert chunks == [result] == [story]
    assert len(requests) == 2
    assert str(limit + 1) in requests[1][0]["messages"][-1]["content"]
    assert all(timeout <= 120 for _, timeout in requests)


@pytest.mark.parametrize("custom", [False, True])
def test_fast_choice_exhausts_the_original_call_allowance_without_publishing(custom):
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService

    draft = "The rain continued. " * 267
    if custom:
        draft = json.dumps({"story_continuation": draft, "effects": {"mood": -1}})
    chunks = []
    with provider((draft, "stop"), (draft, "stop")) as (gen, requests, _):
        gen.quality_level = "fast"
        service = StoryService(gen, language="en")
        with pytest.raises(StoryContinuationFailure, match="story_too_long"):
            if custom:
                service.generate_custom_choice_result("Rain.", "Wait.", {})
            else:
                service.generate_story_continuation(
                    "Rain.", "Wait.", {}, stream_callback=chunks.append
                )
    assert not chunks
    assert len(requests) == 2
    assert all(timeout <= 60 for _, timeout in requests)


@pytest.mark.parametrize("retry", ["quick", "consistency"])
def test_choice_repair_is_checked_again_before_it_can_be_streamed(monkeypatch, retry):
    from src.ai.consistency_validator import (
        ConsistencyIssue,
        ConsistencyValidator,
        ValidationResult,
    )
    from src.game.story_service import StoryService

    first = "Click the Save button." if retry == "quick" else "Mara left the lamp dark."
    if retry == "consistency":
        monkeypatch.setattr(
            ConsistencyValidator,
            "validate_story",
            lambda *_a, **_kw: (
                ValidationResult(passed=True)
                if _kw["story_text"] == "Mara lit the lamp."
                else ValidationResult(
                    passed=False,
                    issues=[ConsistencyIssue("causal", "CRITICAL", "Unlit lamp", "Light it")],
                    fix_instructions="Light the lamp.",
                )
            ),
        )
    chunks = []
    final = "Mara lit the lamp."
    with provider((first, "stop"), ("The lamp was lit. " * 201, "stop"), (final, "stop")) as (
        gen,
        requests,
        _,
    ):
        result = StoryService(gen, language="en").generate_story_continuation(
            "Dark.",
            "Light it.",
            {},
            stream_callback=chunks.append,
            player_state={"week": 3} if retry == "consistency" else None,
        )
    assert chunks == [result] == [final]
    assert len(requests) == 3
    assert "804" in requests[2][0]["messages"][-1]["content"]


@pytest.mark.parametrize("retry", [False, True])
def test_regenerated_daily_story_cannot_exceed_the_same_ceiling(retry):
    story = "At night the lamp still burned."
    chunks = []
    parts = [("Click the Save button.", "stop")] if retry else []
    with provider(*parts, ("Rain fell. " * 451, "stop"), (story, "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert chunks == [result] == [story]
    assert len(requests) == len(parts) + 2
    assert "902" in requests[-1][0]["messages"][-1]["content"]


@pytest.mark.parametrize("changes_preview", [False, True])
def test_opening_repair_preserves_the_live_intro_and_never_appends_a_second_draft(changes_preview):
    from src.game.character_creation import CharacterCreator

    chunks = []
    intro = "The rain stopped."
    final = ("The night fell." if changes_preview else intro) + " Mara went inside."

    class Streaming:
        quality_level = "expert"

        def generate_completion(self, *, prompt, stream_callback, generation_tracker, **kwargs):
            if generation_tracker.consume("prose") == 1:
                stream_callback("The rain")
                stream_callback(" stopped.")
                assert "".join(chunks) == intro
                tail = " She waited." * 200
                stream_callback(tail)
                return intro + tail
            assert "403" in prompt and intro in prompt
            stream_callback(final)
            return final

    def create():
        return CharacterCreator(Streaming(), language="en").generate_opening_story(
            {}, "Mara", "See the sky", stream_callback=chunks.append
        )

    if changes_preview:
        with pytest.raises(ValueError, match="preview"):
            create()
        assert "".join(chunks) == intro
    else:
        assert create() == "".join(chunks) == final


def test_quality_enum_does_not_fall_back_to_expert_limits():
    from src.ai.generator import EventGenerator
    from src.ai.harness.quality_level import QualityLevel

    gen = EventGenerator(api_key="test-only", quality_level=QualityLevel.FAST)
    assert gen.quality_level == gen.rewriter.quality_level == "fast"


@pytest.mark.parametrize("success", [False, True])
def test_daily_segment_rewrite_is_bounded_before_options_or_commit(success):
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.game.daily_event_revision import rewrite_daily_event_atomically
    from tests.test_daily_event_revision import FakeLoop

    loop = FakeLoop()
    original = "Mara waited. " * 420 + "The clock struck."
    loop.current_event.event_description = original
    loop.player_state.current_event_data = loop.current_event.model_dump()
    previous = loop.current_event.model_dump()
    too_long = original.replace("The clock struck.", "Rain fell. " * 31)
    fixed = original.replace("The clock struck.", "The rain stopped.")
    replies = [(too_long, "stop"), (fixed if success else too_long, "stop")]
    if success:
        replies.append((json.dumps(_OPTIONS), "stop"))
    with provider(*replies) as (gen, requests, _):
        loop.ai_generator = gen

        def rewrite():
            return rewrite_daily_event_atomically(
                loop,
                full_story=original,
                segment_to_replace="The clock struck.",
                user_instruction="Make the weather change.",
                language="en",
            )

        if success:
            event = rewrite()
            assert event.event_description == fixed and event.revision == 2
            assert len(requests) == 3
            assert "902" in requests[1][0]["messages"][-1]["content"]
            assert fixed in requests[2][0]["messages"][-1]["content"]
        else:
            with pytest.raises(StoryRewriteFailure, match="story_too_long"):
                rewrite()
            assert len(requests) == 2
            assert (
                loop.current_event.model_dump() == loop.player_state.current_event_data == previous
            )


def test_fast_choice_cannot_commit_an_invalid_edit_when_the_prose_budget_is_spent():
    from src.ai.models import GameEvent
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.game_loop import GameLoop

    chunks = []
    with provider(("Rain fell. " * 401, "stop"), ("Click the Save button.", "stop")) as (
        gen,
        requests,
        _,
    ):
        gen.quality_level = "fast"
        loop = GameLoop(language="en", ai_generator=gen, quality_level="fast")
        try:
            loop.load_game(PlayerState(player_name="Mara", week=3).to_dict())
            loop.current_event = GameEvent(event_description="Rain fell.", **_OPTIONS)
            before = loop.player_state.model_dump()
            with pytest.raises(StoryContinuationFailure):
                loop.make_round_choice(0, stream_callback=chunks.append)
            assert loop.player_state.model_dump() == before
            assert not chunks
        finally:
            loop.shutdown()
    assert len(requests) == 2


@pytest.mark.parametrize("regenerate", [True, False])
def test_fast_rewrite_rejects_an_invalid_edit_even_if_no_further_call_is_possible(regenerate):
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.ai.story_rewriter import StoryRewriter
    from src.game.daily_event_revision import rewrite_daily_event_atomically
    from tests.test_daily_event_revision import FakeLoop

    loop = FakeLoop()
    original = ("Mara waited. " * 208).strip()
    loop.current_event.event_description = original
    loop.player_state.current_event_data = loop.current_event.model_dump()
    before = loop.current_event.model_dump()
    chunks = []
    with provider(
        ("Rain fell. " * 226, "stop"),
        ("Click the Save button.", "stop"),
        (json.dumps(_OPTIONS), "stop"),
    ) as (gen, requests, _):
        gen.rewriter = StoryRewriter(gen.ai_client, "fast")
        loop.ai_generator = gen
        with pytest.raises(StoryRewriteFailure):
            if regenerate:
                gen.regenerate_story(
                    {"timeline": _TIMELINE}, {}, "", "en", stream_callback=chunks.append
                )
            else:
                rewrite_daily_event_atomically(
                    loop,
                    full_story=original,
                    segment_to_replace=original,
                    language="en",
                    user_instruction="Shorten the scene.",
                )
    assert loop.current_event.model_dump() == loop.player_state.current_event_data == before
    assert len(requests) == 2
    assert not chunks


def test_choice_consistency_repair_cannot_deliver_an_invalid_shortened_revision():
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService
    from tests.test_story_generation_repair_gates import _CONFLICT

    chunks = []
    with provider(
        ("Mara opened the door.", "stop"),
        (_CONFLICT, "stop"),
        ("Rain fell. " * 401, "stop"),
        ("Click the Save button.", "stop"),
    ) as (gen, requests, _):
        with pytest.raises(StoryContinuationFailure):
            StoryService(gen, language="en").generate_story_continuation(
                "A sealed gate.",
                "Wait.",
                {},
                player_state={"week": 3},
                stream_callback=chunks.append,
            )
    assert len(requests) == 4 and not chunks


@pytest.mark.parametrize("pass_revision", [False, True])
def test_choice_consistency_rechecks_the_exact_edited_text(pass_revision):
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService
    from tests.test_story_generation_repair_gates import _CONFLICT

    final = "Mara waited for the courier."
    verdict = '{"issues":[],"should_retry":false}' if pass_revision else _CONFLICT
    chunks = []
    with provider(
        ("Mara left immediately.", "stop"),
        (_CONFLICT, "stop"),
        (final, "stop"),
        (verdict, "stop"),
    ) as (gen, requests, _):

        def continue_story():
            return StoryService(gen, language="en").generate_story_continuation(
                "A sealed gate.",
                "Wait.",
                {},
                player_state={"week": 3},
                stream_callback=chunks.append,
            )

        if pass_revision:
            assert continue_story() == final
            assert chunks == [final]
        else:
            with pytest.raises(StoryContinuationFailure):
                continue_story()
            assert chunks == []
        assert len(requests) == 4 and final in requests[3][0]["messages"][-1]["content"]


def test_specific_english_options_cannot_cause_a_second_story_or_fallback():
    story = "Mara held a sealed letter at the foot of the observatory. " + "The bolt held. " * 200
    choices = ["Study the sealed letter", "Restore the brass lock", "Follow the forest path"]
    options = [
        {"text": t, "effects": {"mood": 1}, "likely_choice": i == 0} for i, t in enumerate(choices)
    ]
    chunks = []
    with provider((story, "stop"), (json.dumps({"options": options}), "stop")) as (
        gen,
        requests,
        _,
    ):
        event = _daily(gen, "en", chunks)
    assert [option.text for option in event.options] == choices
    assert len(requests) == 2
    assert chunks == [story.strip()] and event.delivery_notice is None


def test_regeneration_checks_local_issues_on_the_consistency_edit_before_rejudging():
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.game.world_model import WorldModel
    from tests.test_story_generation_repair_gates import _CONFLICT

    state = PlayerState(player_name="Mara", timeline=_TIMELINE.copy(), timeline_version=2)
    chunks = []
    with provider(
        ("Mara left the gate.", "stop"),
        (_CONFLICT, "stop"),
        ("Rain fell. " * 451, "stop"),
        ("Click the Save button.", "stop"),
        ('{"issues":[],"should_retry":false}', "stop"),
    ) as (gen, requests, _):
        with pytest.raises(StoryRewriteFailure):
            gen.regenerate_story(
                state.to_dict(),
                {},
                "",
                "en",
                stream_callback=chunks.append,
                world_model=WorldModel.from_player_state(state),
            )
    assert not chunks and len(requests) == 4


def test_quick_choice_retry_cannot_publish_an_empty_normalized_result():
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService

    chunks = []
    with provider(("Click the Save button.", "stop"), ("energy +5", "stop")) as (gen, requests, _):
        with pytest.raises(StoryContinuationFailure):
            StoryService(gen, language="en").generate_story_continuation(
                "A sealed gate.", "Wait.", {}, stream_callback=chunks.append
            )
    assert len(requests) == 2 and not chunks
