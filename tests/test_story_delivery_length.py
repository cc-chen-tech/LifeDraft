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


@pytest.mark.parametrize("add_command", [False, True])
def test_ordinary_phrases_reach_the_daily_choices_without_a_spurious_retry(add_command):
    story = (
        "They waited for the tide to turn. "
        + "Mara studied the harbor. " * 140
        + "The power system failed. She had to turn off the engine."
    )
    replies = [(story + (" End your turn." if add_command else ""), "stop"), (json.dumps(_OPTIONS), "stop")]
    chunks = []
    with provider(*replies) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [story]
    assert len(requests) == 2
    prompt = requests[-1][0]["messages"][-1]["content"]
    assert story in prompt and "End your turn." not in prompt
    assert event.delivery_notice is None and len(event.options) == 3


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
    prompts = []

    class Streaming:
        quality_level = "expert"

        def generate_completion(self, *, prompt, stream_callback, generation_tracker, **kwargs):
            prompts.append(prompt)
            if generation_tracker.consume("prose") == 1:
                stream_callback("The rain")
                stream_callback(" stopped.")
                assert "".join(chunks) == intro
                tail = " She waited." * 200
                stream_callback(tail)
                return intro + tail
            assert prompt.endswith(intro)
            if len(prompts) == 2:
                assert "403" in prompt
            else:
                assert changes_preview and final in prompt and "visible opening changed" in prompt
            stream_callback(final)
            return final

    def create():
        return CharacterCreator(Streaming(), language="en").generate_opening_story(
            {}, "Mara", "See the sky", stream_callback=chunks.append
        )

    if changes_preview:
        with pytest.raises(ValueError, match="preview"):
            create()
        assert "".join(chunks) == intro and len(prompts) == 3
    else:
        assert create() == "".join(chunks) == final and len(prompts) == 2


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


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("transition", ["A" * 81, "冷" * 91, {"bad": "shape"}])
def test_unused_daily_transition_cannot_invalidate_a_real_choice_or_its_effects(
    scheduled, transition
):
    from src.game.daily_transition import is_valid_daily_transition

    story = "Mara checked the seal. " * 145 + "The bolt held."
    player = PlayerState(player_name="Mara", timeline=_TIMELINE.copy(), timeline_version=2, age=25)
    options = [{**opt, "transition_text": transition} for opt in _OPTIONS["options"]]
    payload = {"options": options}
    if scheduled:
        payload["event_description"] = story
    chunks = []
    with provider((json.dumps(payload), "stop")) as (gen, requests, _):
        if scheduled:
            engine = RoundEventGenerator(
                lambda: player, gen, lambda: "en", MagicMock(), MagicMock(), MagicMock()
            )
            event = engine._generate_scheduled_event(
                [{"description": "Check the seal", "parties": ["Mara"]}],
                player,
                stream_callback=chunks.append,
            )
            assert chunks == [story]
        else:
            event = gen.generate_options_only(story, player.to_dict(), {}, "en")
    assert [opt.text for opt in event.options] == [opt["text"] for opt in options]
    assert [opt.effects for opt in event.options] == [opt["effects"] for opt in options]
    assert [opt.likely_choice for opt in event.options] == [True, False, False]
    assert len({opt.transition_text for opt in event.options}) == 3
    assert all(
        is_valid_daily_transition(opt.transition_text, language="en") for opt in event.options
    )
    assert len(requests) == 1
    assert "80 characters" in requests[0][0]["messages"][-1]["content"]


def test_weekly_transitions_and_invalid_choice_fields_still_use_the_strict_schema():
    from src.ai.option_generator import OptionGenerator

    valid = {
        "text": "Study the chart",
        "effects": {"mood": 2},
        "transition_text": "An old light shines over the waves.",
    }
    bad = {**valid, "transition_text": "A" * 81}
    wrong = {**valid, "text": "A" * 201}
    assert [
        opt.transition_text for opt in OptionGenerator._parse_candidate_options([bad, valid, wrong])
    ] == [valid["transition_text"]]
    assert not OptionGenerator._parse_candidate_options([wrong], daily_mode=True)


@pytest.mark.parametrize("custom", [True, False])
def test_english_letter_passes_before_a_second_post_choice_request(custom):
    from src.game.story_service import StoryService

    letter = (
        "Mara studied the handwritten letter.\n\n'To whoever finds this key—\n\n"
        "I sealed the old dome. Turn it counterclockwise to release the latch.\n\n"
        "—E. Voss'\n\nShe looked up."
    )
    output = (
        json.dumps(
            {"story_continuation": letter, "effects": {"energy": -1, "knowledge": 3, "mood": 1}}
        )
        if custom
        else letter
    )
    with provider((output, "stop")) as (gen, requests, _):
        service = StoryService(gen, language="en")
        if custom:
            result = service.generate_custom_choice_result("A sealed gate.", "Read the letter.", {})
            assert result["effects"]["knowledge"] == 3
            assert result["story_continuation"] == letter
        else:
            chunks = []
            assert (
                service.generate_story_continuation(
                    "A sealed gate.", "Read the letter.", {}, stream_callback=chunks.append
                )
                == letter
            )
            assert chunks == [letter]
        assert len(requests) == 1


def test_real_turn_constructions_share_a_single_story_request():
    story = (
        "One lock to turn. Halfway up the first turn she found a tread. "
        "A voice came from somewhere above the turn. She watched the dome turn again. "
        "Turn it counterclockwise. " + "The bolt held. " * 200
    ).strip()
    chunks = []
    with provider((story, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [story]
    assert len(requests) == 2 and event.delivery_notice is None


@pytest.mark.parametrize(
    "language,n,limit,marker",
    [
        ("en", 1077, 900, "[End Rejected Draft]"),
        ("zh", 2082, 1400, "【上一稿结束】"),
    ],
)
@pytest.mark.parametrize("also_first_person", [False, True])
def test_overrun_repair_ends_with_explicit_reduction_instead_of_minor_edits(
    language, n, limit, marker, also_first_person
):
    oversized = ("Rain. " * n).strip() if language == "en" else "雨" * (n - 1) + "。"
    if also_first_person:
        oversized = (
            ("I waited. " + "Rain. " * (n - 2)).strip()
            if language == "en"
            else "我" + oversized[1:]
        )
    final = ("Rain fell. " * 310 + "She waited.") if language == "en" else "雨落在海面上。" * 132
    chunks = []
    with provider((oversized, "stop"), (final, "stop"), (json.dumps(_OPTIONS), "stop")) as (
        gen,
        requests,
        _,
    ):
        event = _daily(gen, language, chunks)
    assert chunks == [event.event_description] == [final]
    prompt = requests[1][0]["messages"][-1]["content"]
    assert marker in prompt
    tail = prompt.rsplit(marker, 1)[1]
    assert str(n) in tail and str(limit) in tail and str(n - limit) in tail
    assert "fix only the listed issues" not in tail.lower() and "只修正上述问题" not in tail
    if also_first_person:
        assert ("first-person" if language == "en" else "第一人称") in prompt


@pytest.mark.parametrize(
    "language,first,second,final,excess",
    [
        ("zh", "雾" * 1695 + "。", "雨" * 1644 + "。", "雨停了。" * 266, "245"),
        ("en", "Fog. " * 1077, "Rain. " * 931, "The rain stopped. " * 220, "31"),
    ],
    ids=["1696-1645-1064", "1077-931-660"],
)
def test_regeneration_remeasures_the_latest_draft_until_it_fits(
    language, first, second, final, excess
):
    chunks, statuses = [], []
    with provider(*[(draft, "stop") for draft in (first, second, final)]) as (gen, requests, _):
        story = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language=language,
            stream_callback=chunks.append, status_callback=statuses.append,
        )
    assert statuses == ["retry", "retry"]
    assert chunks == [story] == [final.strip()]
    assert len(requests) == 3
    prompt = requests[-1][0]["messages"][-1]["content"]
    assert first.strip() not in prompt and prompt.count(second.strip()) == 1
    feedback = prompt.split(second.strip())[-1]
    assert ("1645" if language == "zh" else "931") in feedback and excess in feedback
    assert all(0 < timeout <= 120 for _, timeout in requests)


@pytest.mark.parametrize("quality,limit", [("fast", 2), ("expert", 5), ("master", 10)])
def test_regeneration_keeps_one_shared_allowance_for_all_overruns(quality, limit):
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.ai.story_rewriter import StoryRewriter

    chunks = []
    parts = [("雨" * (2399 - i) + "。", "stop") for i in range(limit)]
    with provider(*parts) as (gen, requests, events):
        gen.rewriter = StoryRewriter(gen.ai_client, quality)
        with pytest.raises(StoryRewriteFailure, match="story_too_long"):
            gen.regenerate_story(
                {"timeline": _TIMELINE}, {}, "", language="zh", stream_callback=chunks.append
            )
    assert len(requests) == len(events) == limit
    assert not chunks


def test_regeneration_after_multiple_edits_still_requires_third_person_and_no_commands():
    chunks = []
    parts = [
        ("Fog. " * 1037, "stop"),
        ("Rain. " * 959, "stop"),
        ("I clicked the Load button.", "stop"),
        ("Mara inspected the load-bearing wall.", "stop"),
    ]
    with provider(*parts) as (gen, requests, _):
        story = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 4
    assert "first-person" in requests[-1][0]["messages"][-1]["content"]
    assert chunks == [story] == [parts[-1][0]]


def test_regeneration_does_not_spend_the_remaining_calls_on_an_identical_oversized_draft():
    from src.ai.story_exceptions import StoryRewriteFailure

    chunks = []
    with provider(*[("Rain. " * 933, "stop")] * 2) as (gen, requests, _):
        with pytest.raises(StoryRewriteFailure, match="story_too_long"):
            gen.regenerate_story(
                {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
            )
    assert not chunks and len(requests) == 2


@pytest.mark.parametrize("custom", [True, False])
def test_post_choice_dialogue_and_letters_have_a_per_paragraph_quotation_contract(custom):
    from src.game.story_service import StoryService

    story = "She lifted the letter.\n\n“I left the key.”\n\nShe read on.\n\n“Do keep it.”"
    output = json.dumps({"story_continuation": story, "effects": {"mood": 2}}) if custom else story
    with provider((output, "stop")) as (gen, requests, _):
        service = StoryService(gen, language="en")
        if custom:
            assert service.generate_custom_choice_result("Rain.", "Read it.", {})[
                "story_continuation"
            ] == story
        else:
            assert service.generate_story_continuation("Rain.", "Read it.", {}) == story
    assert len(requests) == 1
    prompt = "\n".join(m["content"] for m in requests[0][0]["messages"])
    assert "each paragraph" in prompt and "letters" in prompt and "“…”" in prompt
    if custom:
        assert r"\n" in prompt and "JSON" in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
def test_custom_action_requests_one_json_object_and_never_accepts_detached_effects(language):
    from src.game.story_service import StoryService

    story, option = ("她读完了信。", "拆信") if language == "zh" else ("Mara read the letter.", "Read it.")
    invalid = story + '\n\n{"effects": {"mood": -8}}'
    valid = {"story_continuation": story, "effects": {"mood": 2}}
    with provider((invalid, "stop"), (json.dumps(valid), "stop")) as (gen, requests, _):
        result = StoryService(gen, language=language).generate_custom_choice_result(
            story, option, {}
        )
    assert result == valid and len(requests) == 2
    final_instruction = requests[0][0]["messages"][-1]["content"].split(option)[-1]
    assert "JSON" in final_instruction
    assert "story_continuation" in final_instruction and "effects" in final_instruction
    assert r"\n" in final_instruction


@pytest.mark.parametrize("fits", [True, False])
def test_regeneration_and_length_recovery_are_charged_to_the_same_five_calls(fits):
    from src.ai.story_exceptions import StoryRewriteFailure

    final = "雨停了。" * 282
    parts = [
        ("雾" * 1695 + "。", "stop"),
        ("风" * 1611 + "。", "stop"),
        ("雨" * 1511 + "。", "length"),
        ("天放晴了。", "stop"),
        (final if fits else "雨" * 1444 + "。", "stop"),
    ]
    chunks = []
    with provider(*parts) as (gen, requests, events):

        def regenerate():
            return gen.regenerate_story(
                {"timeline": _TIMELINE}, {}, "", language="zh", stream_callback=chunks.append
            )

        if fits:
            assert regenerate() == final and chunks == [final]
        else:
            with pytest.raises(StoryRewriteFailure, match="story_too_long"):
                regenerate()
            assert not chunks
    assert [e["continuation_index"] for e in events] == [0, 0, 0, 1, 0]
    assert len(requests) == 5
    assert "1517" in requests[4][0]["messages"][-1]["content"]


@pytest.mark.parametrize("foreign", ["沈老师", "周师傅"])
@pytest.mark.parametrize("overlong", [True, False])
def test_cast_repair_removes_unapproved_names_even_when_story_needs_compression(foreign, overlong):
    scene = f"林岚去找{foreign}。{foreign}站在天文台门前，递给她一把旧钥匙。"
    rejected = scene + "雨落在海面上。" * (280 if overlong else 140)
    final = scene.replace(foreign, "管理员") + "雨落在海面上。" * 140
    chunks = []
    with provider((rejected, "stop"), (final, "stop"), (json.dumps(_OPTIONS), "stop")) as (
        gen, requests, _,
    ):
        event = gen.generate_round_event(
            player_state={"player_name": "林岚", "timeline": _TIMELINE, "timeline_version": 2, "week": 0},
            language="zh", character_settings={"name": "林岚"}, round_number=0, round_context="",
            stream_callback=chunks.append,
        )
    assert chunks == [event.event_description] == [final]
    assert event.delivery_notice is None and len(requests) == 3
    prompt = requests[1][0]["messages"][-1]["content"]
    assert foreign in prompt.split("【上一稿全文】")[0]
    tail = prompt.split("【上一稿结束】")[-1]
    assert "名单外" in tail and "通用身份" in tail and "不得换成其他姓名" in tail
    assert "必需" in tail and "保留人物、" not in tail
    assert ("至少删减" in tail) == overlong
    assert foreign not in requests[-1][0]["messages"][-1]["content"]


@pytest.mark.parametrize("foreign", ["沈老师", "周师傅"])
def test_repeated_unknown_person_in_shorter_draft_cannot_be_delivered(foreign):
    scene = f"林岚去找{foreign}。{foreign}站在天文台门前，递给她一把旧钥匙。"
    chunks = []
    with provider((scene + "雨落在海面上。" * 280, "stop"), (scene + "雨停了。" * 245, "stop")) as (
        gen, requests, _,
    ):
        with pytest.raises(StoryGenerationFailure):
            gen.generate_round_event(
                player_state={"player_name": "林岚", "timeline": _TIMELINE, "timeline_version": 2, "week": 0},
                language="zh", character_settings={"name": "林岚"}, round_number=0, round_context="",
                stream_callback=chunks.append,
            )
    assert not chunks and len(requests) == 2


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("operation", ["regenerate", "opening", "choice", "daily"])
def test_whole_story_edits_shorten_the_actual_scene_and_preserve_key_sentences(language, operation):
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    if language == "zh":
        scene = "林岚望向天文台。"
        detail = "潮" * 75 + "。"
        end = "她收好钥匙。"
        final = scene + "海面映出微光。" * (140 if operation in {"regenerate", "daily"} else 47) + end
        markers = ("精简这份原稿", "四个自然段", "结尾", "关键句", "每段约")
    else:
        scene, detail, end = "Mara waited.", ("Rain. " * 49).strip(), "She kept the key."
        final = scene + " Light filled the room." * (155 if operation in {"regenerate", "daily"} else 80) + " " + end
        markers = ("Shorten this draft", "four compact paragraphs", "ending", "key sentences", "words each")
    gap = "" if language == "zh" else " "
    rejected = "\n\n".join([scene + gap + detail] + [detail] * 20 + [detail + gap + end])
    chunks = []
    replies = [(rejected, "stop"), (final, "stop")]
    if operation == "daily":
        replies.append((json.dumps(_OPTIONS), "stop"))
    with provider(*replies) as (gen, requests, _):
        if operation == "regenerate":
            result = gen.regenerate_story(
                {"timeline": _TIMELINE}, {}, "", language=language, stream_callback=chunks.append
            )
        elif operation == "opening":
            result = CharacterCreator(gen, language=language).generate_opening_story(
                {}, "Mara", "The sky", stream_callback=chunks.append
            )
        elif operation == "choice":
            result = StoryService(gen, language=language).generate_story_continuation(
                scene, end, {}, stream_callback=chunks.append
            )
        else:
            result = _daily(gen, language, chunks).event_description
    assert result == final == "".join(chunks)
    assert len(requests) == len(replies)
    prompt = requests[1][0]["messages"][-1]["content"]
    assert rejected in prompt
    instructions = prompt.split(rejected)[-1]
    assert all(marker in instructions for marker in markers)
    assert "保留人物、" not in instructions and "preserving the cast" not in instructions


@pytest.mark.parametrize("language", ["zh", "en"])
def test_compress_only_selected_text_without_restructuring_the_entire_story(language):
    if language == "en":
        before, selection, after = "Rain fell. " * 410, "Mara turned.", " A bell rang."
        invalid, accepted, expected = "Cold. " * 120, "She waited.", "only the selected passage"
    else:
        before, selection, after = "雨停了。" * 320, "她转过身。", "钟响了。"
        invalid, accepted, expected = "雨" * 200 + "。", "她停住。", "仅精简所选段落"
    original = before + selection + after
    fixed = before + accepted + after
    with provider((before + invalid + after, "stop"), (fixed, "stop")) as (gen, requests, _):
        result = gen.rewrite_story_segment(
            original, selection, "Make her wait.", {}, "", language=language,
            player_state={"timeline": _TIMELINE},
        )
    assert result == fixed and len(requests) == 2
    tail = requests[1][0]["messages"][-1]["content"].split(invalid)[-1]
    assert expected in tail and "每段约" not in tail and "words each" not in tail and "情节提纲" not in tail and "plot notes" not in tail


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_draft_paragraph_target_uses_the_same_band_as_the_rejected_chapter(quality, language):
    from src.ai.budgets import resolve_narrative_budget
    from src.ai.prose_length import draft_correction

    budget = resolve_narrative_budget("round", "regenerate", quality, language)
    band = budget.length
    token = "雾" if language == "zh" else "Fog. "
    assert draft_correction(token * band.target_max, budget) == ""
    guidance = draft_correction(token * (band.target_max + 1), budget)
    target = band.target_min + (band.target_max - band.target_min) // 5
    if language == "zh":
        assert f"约{target}字" in guidance and f"每段约{target // 4}字" in guidance
    else:
        assert f"Aim for {target} words" in guidance and f"{target // 4} words each" in guidance


@pytest.mark.parametrize("language", ["en", "zh"])
def test_stalled_regeneration_rebuilds_the_scene_with_a_tighter_dialogue_plan(language):
    if language == "zh":
        drafts = ["雨" * (size - 1) + "。" for size in (1696, 1645, 1612, 1608)]
        ending = "她合上图册。"
        final = "林岚核对星图。" * 128 + ending
        hint = "对话至多三轮"
    else:
        drafts = ["Rain. " * size for size in (1080, 997, 987, 938)]
        ending = "She closed the book."
        final = "Mara reviewed the chart. " * 139 + ending
        hint = "at most three brief exchanges"
    chunks = []
    with provider(*[(d, "stop") for d in drafts + [final]]) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language=language, stream_callback=chunks.append
        )
    assert len(requests) == 5 and chunks == [result] == [final]
    assert hint not in requests[0][0]["messages"][-1]["content"]
    assert hint not in requests[1][0]["messages"][-1]["content"]
    for i in range(2, len(requests)):
        prompt = requests[i][0]["messages"][-1]["content"]
        latest = drafts[i - 1].strip()
        assert latest in prompt and hint in prompt.split(latest)[-1]
        assert drafts[i - 2].strip() not in prompt


def test_maples_turning_in_autumn_do_not_trigger_an_english_rewrite():
    draft = (
        "By September, the maples on the hill were just starting to turn. "
        "The first maples along the cliff road had begun to turn, and the nights came earlier now. "
        + "Mara checked the dome. " * 130
        + "She shut the door."
    )
    chunks = []
    with provider((draft, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert len(requests) == 2 and event.delivery_notice is None
    assert chunks == [event.event_description] == [draft]


def test_dome_rotation_with_intervening_adverb_keeps_the_first_daily_draft():
    story = (
        "She studied the boarded window that would need to come down before "
        "the dome could ever turn again. "
        + "Mara checked the brass fittings. " * 123
        + "The door swung shut."
    )
    chunks = []
    with provider((story, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert len(requests) == 2 and event.delivery_notice is None
    assert chunks == [event.event_description] == [story]


def test_renovating_a_building_does_not_force_another_whole_chapter_generation():
    story = (
        "The council would vote on whether to seal the dome and turn the building "
        "into a storage shed for the harbor authority. "
        + "Mara inspected the brass fittings. " * 122
        + "She wondered how much of the dome one person with a brush could actually save."
    )
    chunks = []
    with provider((story, "stop"), ("Mara shut the door.", "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1 and chunks == [result] == [story]


def test_another_bend_on_the_stairway_keeps_the_first_daily_story_and_its_choices():
    story = (
        "Halfway up the first turn she found a tread. "
        + "Mara inspected the wooden stairs. " * 120
        + "She climbed the rest of the turn, keeping her steps quiet."
    )
    chunks = []
    with provider((story, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [story]
    assert len(requests) == 2 and story in requests[-1][0]["messages"][-1]["content"]
    assert event.delivery_notice is None and len(event.options) == 3


@pytest.mark.parametrize(
    "length,revised_handoff",
    [
        (350, '"Your turn, since it\'s your key that got us this far."'),
        (250, '"Your turn," the woman said. "Since it\'s your key that got us this far."'),
    ],
)
def test_quoted_key_handoff_survives_three_cuts_and_the_last_length_repair(length, revised_handoff):
    handoff = '"Your turn, since it\'s your key that got us this far."'
    final = "Rain fell. " * length + "The woman stepped back. " + revised_handoff + " Mara knelt down."
    chunks = []
    with provider(
        ("Rain fell. " * 100, "length"),
        ("Wind rose. " * 200, "length"),
        ("Thunder rolled. " * 200, "length"),
        ("The woman stepped back. " + handoff, "stop"),
        (final, "stop"),
        (json.dumps(_OPTIONS), "stop"),
    ) as (gen, requests, events):
        event = _daily(gen, "en", chunks)
    assert [e["continuation_index"] for e in events[:5]] == [0, 1, 2, 3, 0]
    assert len(requests) == 6 and handoff in requests[4][0]["messages"][-1]["content"]
    assert chunks == [event.event_description] == [final]
    assert event.delivery_notice is None and len(event.options) == 3
    assert final in requests[-1][0]["messages"][-1]["content"]


def test_materials_for_restoring_the_plaster_do_not_force_an_extra_regeneration():
    story = (
        "The village wanted to turn the building into a storage shed. "
        + "Mara inspected the damaged plaster. " * 112
        + '"That\'s where the plaster\'s gone to mush. You\'ll not save it with soap."'
    )
    chunks = []
    with provider((story, "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1 and chunks == [result] == [story]


@pytest.mark.parametrize("custom", [False, True])
def test_key_instructions_after_a_choice_are_delivered_without_rewriting(custom):
    from src.game.story_service import StoryService

    text = 'The note read, "Do not force the key. Turn it left, then listen." Mara held still.'
    effects = {"energy": -1, "knowledge": 3, "mood": 1}
    output = json.dumps({"story_continuation": text, "effects": effects}) if custom else text
    with provider((output, "stop")) as (gen, requests, _):
        service = StoryService(gen, language="en")
        if custom:
            result = service.generate_custom_choice_result("A sealed gate.", "Read the note.", {})
            assert result["story_continuation"] == text and result["effects"] == effects
        else:
            chunks = []
            result = service.generate_story_continuation(
                "A sealed gate.", "Read the note.", {}, stream_callback=chunks.append
            )
            assert chunks == [result] == [text]
        assert len(requests) == 1


@pytest.mark.parametrize(
    "language,name,foreign,body,accepted,marker",
    [
        (
            "zh", "林岚", "沈老师",
            "林岚去找沈老师。沈老师在天文台门前递给她一把旧钥匙。" + "雨落在海面上。" * 280,
            "林岚去找管理员。管理员递给她一把旧钥匙。" + "雨落在海面上。" * 140,
            "【上一稿结束】",
        ),
        (
            "en", "Mara", "John Mason",
            "John Mason, the teacher, told Mara to wait. " + "Rain fell. " * 500,
            "The teacher told Mara to wait. " + "Rain fell. " * 310,
            "[End Rejected Draft]",
        ),
    ],
    ids=["zh", "en"],
)
def test_name_rejected_before_compression_is_identified_after_the_entire_draft(
    language, name, foreign, body, accepted, marker
):
    chunks = []
    with provider((body, "stop"), (accepted, "stop"), (json.dumps(_OPTIONS), "stop")) as (
        gen, requests, _,
    ):
        event = gen.generate_round_event(
            player_state={"player_name": name, "timeline": _TIMELINE, "timeline_version": 2, "week": 0},
            language=language, character_settings={"name": name}, round_number=0, round_context="",
            stream_callback=chunks.append,
        )
    prompt = requests[1][0]["messages"][-1]["content"]
    assert marker in prompt
    instructions = prompt.split(marker)[-1]
    assert foreign in instructions and ("至少删减" if language == "zh" else "Cut at least") in instructions
    assert chunks == [event.event_description] == [accepted.strip()] and len(requests) == 3
    assert foreign not in requests[-1][0]["messages"][-1]["content"]


@pytest.mark.parametrize(
    "sentence",
    [
        "She measured the dome's drift with a borrowed level and a notebook.",
        '"Then turn it by hand and let me see."',
        '"The ring won\'t turn." "The ring is supposed to turn."',
        "“I've been up here three days with a level and a notebook, and that's the whole of it.”",
        "That's a decision for the person holding the level, not for me.",
        "The workbench held a few survivors: a brass level, a tin of dried-out grease, and a ledger.",
        "The key fit the lock with a stiff turn.",
        "One turn of the crank, and the whole thing moves a hair's width.",
        "“You’ll not turn it from the ground floor.”",
        "“A vote to decide whether it’s worth the money to save it.”",
        "She reached for her spirit level.",
        "He lifted the bubble level up to eye height.",


    ],
)
def test_physical_action_keeps_the_first_regenerated_chapter(sentence):
    draft = "Mara checked the brass fittings. " * 115 + sentence
    chunks = []
    with provider((draft, "stop"), ("Mara closed the door.", "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1
    assert chunks == [result] == [draft]


@pytest.mark.parametrize(
    "observation",
    [
        '“Your mother left the level on the desk for a reason,” he said. '
        "Mara stood alone with the level in her hand.",
        "He gestured at the dome. “They’ll want to turn this into a café, I expect.”",
        "She held the spirit level. She moved the level a quarter turn. "
        "She set the level again and sighted along the track, the brass bubble trembling.",
        "The stairway had rusted into a slow spiral. Mara counted each turn as she climbed.",
    ],
)
def test_physical_references_do_not_exhaust_regeneration_attempts(observation):
    # Either complete draft used to be rejected, even on the final attempt.
    draft = "Mara stepped into the old observatory. " * 95 + observation
    chunks = []
    with provider((draft, "stop"), (draft, "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1
    assert chunks == [result] == [draft]


def test_stairwell_dialogue_keeps_the_first_daily_draft_and_three_choices():
    draft = (
        "Halfway up the first turn she found a tread. "
        + "Mara inspected the wooden stairs. " * 115
        + 'The stairwell waited above her, dark and patient.\n\n"One more turn," she said.'
    )
    chunks = []
    with provider((draft, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [draft]
    assert len(requests) == 2 and draft in requests[-1][0]["messages"][-1]["content"]
    assert event.delivery_notice is None and len(event.options) == 3


def test_manual_motion_does_not_hide_an_actual_command_or_stream_the_rejected_draft():
    story = "Mara checked the brass fittings. " * 115 + '"Then turn it by hand and let me see."'
    with_ui = story + " Click End Turn."
    chunks = []
    with provider((with_ui, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert len(requests) == 2 and "Click End Turn" not in str(requests[-1][0]["messages"])
    assert chunks == [event.event_description] == [story]
    assert event.delivery_notice is None and len(event.options) == 3


@pytest.mark.parametrize(
    "language,text",
    [
        (
            "zh",
            "林岚蹲在天文台台阶上，把信纸展开。海风从坡下卷上来，纸角扑簌簌地抖。"
            "\n\n“致打开这扇门的人：\n\n我是当年的值班员。\n\n我把星图留在了观测室。\n\n周明远”"
            "\n\n林岚仔细读了两遍。",
        ),
        ("en", "Mara tried the key. The key fit the lock with a stiff turn."),
    ],
)
def test_custom_choice_keeps_the_first_physical_action_and_effects(language, text):
    from src.game.story_service import StoryService

    effects = {"energy": -1, "knowledge": 3, "mood": 1}
    output = {"story_continuation": text, "effects": effects}
    with provider((json.dumps(output), "stop")) as (gen, requests, _):
        result = StoryService(gen, language=language).generate_custom_choice_result(
            "A sealed gate." if language == "en" else "一扇锁住的门。",
            "Try the key." if language == "en" else "先拆信读完。",
            {},
        )
    assert result["story_continuation"] == text
    assert result["effects"] == effects and len(requests) == 1


@pytest.mark.parametrize("control", ["", " Click End Turn.", " Press Save.", " Choose Level."])
def test_instrument_references_reach_the_option_prompt_without_a_rewrite(control):
    story = (
        "Mara reached for a spirit level. "
        + "The harbor was quiet. " * 36
        + "Mara lowered the level and looked out. She watched the tug turn its nose toward the sea. "
        + "A gull called. " * 125
        + '"It might save you a broken rib," she said.'
    )
    replies = [(story + control, "stop"), (json.dumps(_OPTIONS), "stop")]
    chunks = []
    with provider(*replies) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [story] == [event.event_description]
    assert len(requests) == 2
    prompt = requests[-1][0]["messages"][-1]["content"]
    assert story in prompt and (not control or control not in prompt)
    assert len(event.options) == 3 and event.delivery_notice is None


@pytest.mark.parametrize(
    "scene",
    [
        '"Turn what?" she asked, following his gesture.\n\n"The wheel."',
        "She climbed faster, and the fifth turn opened onto a narrow gallery.",
        "He tipped his king over with one finger, conceding the game, and stood.",
        "The light made the dust between them turn slow and gold.",
        "He set the level on the sill. " + "The harbor was quiet. " * 58
        + '“So you brought a level to prove it.” “I brought a level because I wanted to be sure.”',
        "She tried the lock. The door gave on the second turn.",
        "She looked at the level again. The bubble held.",
    ],
)
def test_literal_references_after_compression_reach_the_reader_and_options(scene):
    oversized = "The fog rolled in. " * 230 + "Mara opened the door."
    accepted = "The fog rolled in. " * 130 + "Mara opened the door. " + scene
    chunks = []
    with provider((oversized, "stop"), (accepted, "stop"), (json.dumps(_OPTIONS), "stop")) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert len(requests) == 3
    assert chunks == [event.event_description] == [accepted]
    assert accepted in requests[-1][0]["messages"][-1]["content"]
    assert len(event.options) == 3 and event.delivery_notice is None


def test_instruction_in_a_letter_keeps_custom_choice_text_and_effects():
    from src.game.story_service import StoryService

    text = 'Mara unfolded the letter. “Turn it twice to the left, then once to the right, and wait.”'
    effects = {"energy": -1, "knowledge": 3}
    output = {"story_continuation": text, "effects": effects}
    with provider((json.dumps(output), "stop")) as (gen, requests, _):
        result = StoryService(gen, language="en").generate_custom_choice_result(
            "A locked door.", "Read the letter.", {},
        )
    assert len(requests) == 1
    assert result["story_continuation"] == text
    assert result["effects"] == effects


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("outcome", ["fits", "still_long", "changed"])
def test_last_opening_edit_budgets_for_the_visible_preview(language, outcome):
    from src.ai.budgets import GenerationCallTracker, NarrativeKind, resolve_scene_budget
    from src.ai.prose_length import StoryTooLongError, generate_bounded_prose

    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", language)
    tracker = GenerationCallTracker(budget)
    preview, sentence = ("The fog lifted.", " Rain fell.") if language == "en" else ("雾散了。", "雨停。")
    draft = preview + sentence * 470
    target = 150 if language == "en" else 100
    result = (preview if outcome != "changed" else "") + sentence * (220 if outcome == "still_long" else target)
    prompts = []

    def generate(prompt):
        prompts.append(prompt)
        tracker.consume("prose")
        if len(prompts) == 1:
            # The original and three length recoveries used four slots.
            for _ in range(3):
                tracker.consume("prose")
            return draft
        return result

    def run():
        return generate_bounded_prose("opening", tracker, generate, opening_preview=lambda: preview)

    if outcome == "fits":
        assert run() == result
    elif outcome == "still_long":
        with pytest.raises(StoryTooLongError):
            run()
    else:
        with pytest.raises(ValueError, match="preview"):
            run()
    assert len(prompts) == 2
    assert tracker.prose_calls == budget.prose_call_limit == 5
    assert prompts[-1].endswith(preview)
    assert ("317 more words" if language == "en" else "再写约316字") in prompts[-1]


@pytest.mark.parametrize(
    "scene",
    [
        "She carried her notebook and her tape and her level through the dim round room. "
        "She tucked the level under her arm.",
        "She climbed the spiral stairs, the smell of dust growing stronger with each turn. "
        "She set the level down and knelt to take her first reading. She held up the level. "
        "The bubble of the level trembled. She looked at the keys, then at the level in her hands. "
        '"It changes the load on the ring."',
    ],
)
def test_measurement_drafts_stream_without_spending_the_second_attempt(scene):
    draft = scene + " Mara inspected the wooden door." * 111
    chunks = []
    with provider((draft, "stop"), (draft, "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1
    assert chunks == [result] == [draft]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_last_opening_revision_assigns_a_separate_budget_to_the_ending(language):
    from src.ai.budgets import GenerationCallTracker, NarrativeKind, resolve_scene_budget
    from src.ai.prose_length import generate_bounded_prose

    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", language)
    tracker = GenerationCallTracker(budget)
    preview = "风" * 37 + "。" if language == "zh" else "The " + "old " * 36 + "door."
    draft = preview + ("风" * 907 + "。" if language == "zh" else " Wind." * 908)
    revised = preview + ("雨停。" * 94 if language == "zh" else " Rain stopped." * 141)
    prompts = []

    def generate(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            for _ in range(4):
                tracker.consume("prose")
            return draft
        tracker.consume("prose")
        return revised

    assert generate_bounded_prose("opening", tracker, generate, opening_preview=lambda: preview) == revised
    assert len(prompts) == 2 and tracker.prose_calls == 5
    assert prompts[-1].endswith(preview)
    assert ("282 more words" if language == "en" else "再写约282字") in prompts[-1]
    assert ("including the last paragraph" if language == "en" else "包括结尾段") in prompts[-1]
    assert ("80 words at most" if language == "en" else "每段最多80字") in prompts[-1]


@pytest.mark.parametrize(
    "scene",
    [
        "Mara intended to find out what it would take to turn the lamp back on.",
        "The stairway had rusted into a slow, groaning spiral, and Mara counted each turn as she climbed. At the ninth turn, the railing gave way beneath her grip.",
        "Someone had pried up a tread in this stairwell. She took the keys from her belt and held them up to the flashlight. \"One turn at a time,\" she said, and started up.",
        "She held the spirit level up against the doorframe. The bubble drifted a hair to the left. \"But you're the first to bring a level.\"",
        "The level’s bubble trembled. She had a level she had to return by evening, and a notebook full of figures. She looked at the level, then at the door.",
        "She looked at the level one more time. The bubble held. She slid the level a hand’s width left. The bubble shivered, then climbed.",
    ],
)
def test_ordinary_measurements_and_turns_stream_the_first_draft(scene):
    draft = scene + " Mara inspected the wooden door." * 111
    chunks = []
    with provider((draft, "stop"), (draft, "stop")) as (gen, requests, _):
        result = gen.regenerate_story(
            {"timeline": _TIMELINE}, {}, "", language="en", stream_callback=chunks.append
        )
    assert len(requests) == 1
    assert chunks == [result] == [draft]


@pytest.mark.parametrize(
    "scene",
    [
        "She still hadn't found the nerve to turn it in a lock.",
        "Then a groan, a shriek of old metal, and the wheel gave—one full turn.",
        "She set the level on the rail, crouched, and watched the bubble shiver. He looked at her level, then at her.",
        "She looked at her notebook, at the shivering bubble of the level, at the green dome overhead.",
        "\"Who left the level in the shed?\" \"The level was my father’s.\" She lifted the level, sighted along the worn frame, and laid it flat. A bubble drifted. She was carrying the level toward the workshop.",
    ],
)
@pytest.mark.parametrize("add_command", [False, True])
def test_physical_story_fragments_reach_options_on_first_prose_request(scene, add_command):
    _assert_story_reaches_options(scene, add_command)


@pytest.mark.parametrize(
    "scene",
    [
        "The old man climbed the stair slowly, pausing on each turn to catch his breath.",
        "Three days to turn a notebook full of measurements into something a room full of people would believe.",
        "She looked up at the building she had come here to save.",
        "She needed to see the foundation level before she decided. The cellar, if it was safe.",
        "Mara turned back to the doorframe, set her level against it once more, and began to measure.",
        "The level was an old spirit level, its bubble sluggish and yellow.",
        "She fetched the level again and laid it along the sill. The bubble crept left.",
        "She held a spirit level. She turned back to the level and made a note in the notebook.",
        "She left the level in the shed. Neither man spoke as the level settled, true and steady, between them.",
    ],
)
@pytest.mark.parametrize("add_command", [False, True])
def test_story_phrases_reach_options(scene, add_command):
    _assert_story_reaches_options(scene, add_command)


def _assert_story_reaches_options(scene, add_command):
    story = scene + " Mara inspected the wooden door." * 110
    replies = [(story + (" End your turn." if add_command else ""), "stop"), (json.dumps(_OPTIONS), "stop")]
    chunks = []
    with provider(*replies) as (gen, requests, _):
        event = _daily(gen, "en", chunks)
    assert chunks == [event.event_description] == [story]
    assert len(requests) == 2
    prompt = requests[-1][0]["messages"][-1]["content"]
    assert story in prompt and "End your turn." not in prompt
    assert event.delivery_notice is None and len(event.options) == 3


@pytest.mark.parametrize(
    "scene",
    [
        "They want to turn this place into a café.",
        "Mara set the level on the stone sill. The woman looked at the seam, then at Mara’s level.",
        "The level's bubble drifted. She looked at the level one more time. The bubble held. "
        "She lifted the level, wiped grit from its base, and set it down again.",
    ],
)
@pytest.mark.parametrize("add_command", [False, True])
def test_accented_conversions_and_repeated_instruments_reach_options(scene, add_command):
    _assert_story_reaches_options(scene, add_command)
