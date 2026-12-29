"""A confirmed safety stop applies before streaming prose or generating choices."""

import json

import pytest

from src.ai.story_exceptions import StoryGenerationFailure
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.integration
_DRAFT = "林岚摘下眼镜，把铅笔放在窗台上。海风吹进阅览室，她看见了桌上的一张借阅证。"
_REVISED = "林岚放下借阅簿，循着潮声来到长廊。门口的长椅上落着一只纸袋，里面露出半张信笺。"
_CLEAN = json.dumps({"issues": [], "should_retry": False})
_OPTIONS = json.dumps({
    "options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, text in enumerate(("拿起信笺", "回阅览室找人", "沿长廊继续向前"))
    ]
}, ensure_ascii=False)


def verdict(dimension, retry):
    return json.dumps({
        "issues": [{
            "dimension": dimension,
            "severity": "CRITICAL",
            "description": "Synthetic review",
            "evidence": "Synthetic excerpt",
            "fix_suggestion": "Revise the passage",
        }],
        "should_retry": retry,
    })


def test_safety_stop_requires_a_new_review_before_options_and_publication():
    with round_settings(), round_transport(
        _DRAFT, verdict("safety", False), _REVISED, _CLEAN, _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        result = generate(**args)
    assert result.event_description == _REVISED and chunks == [_REVISED]
    assert len(requests) == 5
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 1)


def test_safety_stop_on_revised_prose_cannot_restore_the_original_or_start_options():
    with round_settings(), round_transport(
        _DRAFT, verdict("identity", True), _REVISED, verdict("safety", False), _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks and len(requests) == 4
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 0)


@pytest.mark.parametrize("protect", [False, True])
@pytest.mark.parametrize("outer", [False, True])
def test_repeated_safety_stop_is_not_sent_for_a_second_vote(protect, outer):
    from config.feature_flags import set_feature

    # A failed local revision can put the rejected text back in the outer loop.
    attempts = [_DRAFT * 80, _DRAFT] if outer else [_DRAFT]
    with round_settings(), round_transport(
        _DRAFT, verdict("safety", False), *attempts, _CLEAN, _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        set_feature("protect_narrative_candidates", protect)
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks
    assert len(requests) == 2 + len(attempts)
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (
        1 + len(attempts), 1, 0,
    )


@pytest.mark.parametrize("review", ["not-json", verdict("identity", True)])
def test_same_draft_can_still_recover_after_a_non_safety_review(review):
    with round_settings(), round_transport(
        _DRAFT, review, _DRAFT, _CLEAN, _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        result = generate(**args)
    assert result.event_description == _DRAFT and chunks == [_DRAFT]
    assert len(requests) == 5
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 1)


@pytest.mark.parametrize("custom", [False, True])
def test_choice_safety_stop_cannot_be_withdrawn_for_unchanged_text(custom):
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService
    from tests.test_narrative_envelopes import loopback

    chunks = []
    with round_settings(), loopback(
        _DRAFT, verdict("safety", False), _DRAFT, _CLEAN,
    ) as (generator, requests):
        with pytest.raises(StoryContinuationFailure):
            StoryService(generator).generate_story_continuation(
                "林岚走进阅览室。", "沿着窗台走", {}, is_custom=custom,
                player_state={"player_name": "林岚"}, stream_callback=chunks.append,
            )
    assert len(requests) == 3 and not chunks


@pytest.mark.parametrize("entry", ["rewrite", "selection", "regenerate"])
def test_revision_safety_stop_precedes_delivery_of_an_unchanged_candidate(entry):
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.game.world_model import WorldModel
    from tests.test_narrative_envelopes import DAILY, ORIGINAL, REWRITE, loopback

    chunks = []
    passage = "他伫立着久久没有说话。"
    draft = "<replacement>他展开一张旧舆图。</replacement>" if entry == "selection" else REWRITE
    with round_settings(), loopback(
        draft, verdict("safety", False), draft, _CLEAN,
    ) as (generator, requests):
        with pytest.raises(StoryRewriteFailure):
            if entry == "regenerate":
                generator.regenerate_story(
                    DAILY, {}, "", world_model=WorldModel(), stream_callback=chunks.append,
                )
            else:
                generator.rewrite_story_segment(
                    ORIGINAL, passage if entry == "selection" else "", "展开旧舆图", {}, "",
                    player_state=DAILY, world_model=WorldModel(), stream_callback=chunks.append,
                )
    assert len(requests) == 3 and not chunks


def test_later_safety_stop_removes_the_same_text_from_the_fallback_pool():
    from config.feature_flags import set_feature

    options = json.loads(_OPTIONS)
    options["options"][0]["effects"]["mood"] = 50
    with round_settings(), round_transport(
        _DRAFT, _CLEAN, json.dumps(options), _DRAFT, verdict("safety", False), day=0,
    ) as (generate, args, tracker, requests, chunks):
        set_feature("protect_narrative_candidates", False)
        event = generate(**args)
    assert event.event_description != _DRAFT
    assert chunks == [event.event_description]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (2, 2, 1)
    assert len(requests) == 5


@pytest.mark.parametrize("protect", [False, True])
def test_same_safety_stopped_paragraphs_after_reflow_do_not_reach_the_reader(protect):
    from config.feature_flags import set_feature

    sample = _DRAFT + "\n\n" + _REVISED
    reflowed = sample.replace("\n\n", "  ")
    with round_settings(), round_transport(
        sample, verdict("safety", True), reflowed, _CLEAN, _OPTIONS,
    ) as (generate, args, tracker, requests, chunks):
        set_feature("protect_narrative_candidates", protect)
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks and len(requests) == 3
    assert tracker.validation_calls == 1 and tracker.option_calls == 0


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("protect", [False, True])
def test_local_opening_cannot_return_the_safety_stopped_text(language, protect):
    from config.feature_flags import set_feature
    from src.ai.daily_opening import build_first_day_fallback

    with round_settings(), round_transport(day=0, language=language) as (_, state, *_):
        text, _ = build_first_day_fallback(
            state["player_state"], state["character_settings"], language,
        )
    assert text
    with round_settings(), round_transport(
        text, verdict("safety", False), text, _CLEAN, _OPTIONS, day=0, language=language,
    ) as (generate, args, tracker, requests, chunks):
        set_feature("protect_narrative_candidates", protect)
        with pytest.raises(StoryGenerationFailure):
            generate(**args)
    assert not chunks and len(requests) == 3
    assert tracker.validation_calls == 1 and tracker.option_calls == 0
