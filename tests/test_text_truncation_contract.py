"""Reproduce provider token limits at the SDK boundary, including nested cuts."""

from __future__ import annotations

import json
import time
from dataclasses import replace

import httpx
import pytest

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import _run_text_checks
from src.ai.budgets import (
    GenerationBudgetExceeded,
    GenerationCallTracker,
    GenerationOperation,
    NarrativeKind,
    resolve_narrative_budget,
)
from src.ai.client import AIResponseTruncatedError
from src.observability.model_telemetry import classify_model_error
from src.services.base_extraction import BaseExtractionService
from tests.story_provider import provider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def features():
    reset_features()
    set_feature("truncation_recovery", True)
    yield
    reset_features()


@pytest.mark.parametrize("stream", [False, True])
def test_double_cut_preserves_all_parts_language_and_usage(stream):
    # The middle part ends in punctuation, but the provider explicitly says length.
    parts = [("A sealed ", "length"), ("observatory.", "length"), (' "Come in."', "stop")]
    with provider(*parts) as (gen, requests, events):
        chunks = []
        story = gen.generate_completion(
            "Open with a traveler.",
            language="en",
            max_tokens=240,
            thinking=False,
            request_timeout=7.5,
            stream_callback=chunks.append if stream else None,
        )
    assert story == 'A sealed observatory. "Come in."'
    if stream:
        assert "".join(chunks) == story
    assert [body["max_tokens"] for body, _ in requests] == [240, 496, 496]
    for body, timeout in requests[1:]:
        assert timeout == 7.5
        assert body["thinking"] == {"type": "disabled"}
        assert "Continue" in body["messages"][-1]["content"]
        assert "截断" not in body["messages"][-1]["content"]
    assert "observatory." in str(requests[-1][0]["messages"])
    assert [event["finish_reason"] for event in events] == ["length", "length", "stop"]
    assert [event["output_size"] for event in events] == [len(text) for text, _ in parts]
    assert [event["max_tokens"] for event in events] == [240, 496, 496]
    assert [event["continuation_index"] for event in events] == [0, 1, 2]
    assert [event["completion_tokens"] for event in events] == [3, 3, 3]
    assert [event["retry_index"] for event in events] == [0, 1, 2]
    assert "observatory" not in json.dumps(events)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_round_story_keeps_language_and_does_not_retry_a_complete_quote(language):
    parts = (
        [("The traveler ", "length"), ('says "Wait."', "stop")]
        if language == "en"
        else [
            ("她推开门，", "length"),
            ("说：“回家吧。”", "stop"),
        ]
    )
    with provider(*parts) as (gen, requests, events):
        story = gen.story_gen._call_required_round_story(
            language=language,
            system_prompt="s",
            user_prompt="story",
            max_tokens=4096,
        )
    assert story == "".join(text for text, _ in parts)
    assert len(requests) == len(events) == 2
    assert ("Continue" if language == "en" else "继续") in requests[1][0]["messages"][-1]["content"]


def test_all_parts_cut_fails_closed_and_accounts_for_every_http_response():
    with provider(*[("secret fragment.", "length")] * 4) as (gen, requests, events):
        with pytest.raises(AIResponseTruncatedError) as caught:
            gen.generate_completion("private prompt", max_tokens=6144)
    assert [body["max_tokens"] for body, _ in requests] == [6144, 8000, 8000, 8000]
    assert len(events) == 4
    assert all(e["finish_reason"] == "length" for e in events)
    assert classify_model_error(caught.value) == "truncated"
    assert "secret fragment" not in str(caught.value) + json.dumps(events)
    assert "private prompt" not in json.dumps(events)


def test_continuation_cannot_return_a_partial_draft_on_budget_exhaustion():
    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "zh"
    )
    tracker = GenerationCallTracker(replace(budget, prose_call_limit=1))
    with provider(("故事未完", "length")) as (gen, requests, events):
        with pytest.raises(GenerationBudgetExceeded):
            gen.story_gen._call_required_round_story(
                language="zh",
                generation_tracker=tracker,
                system_prompt="system",
                user_prompt="story",
            )
    assert len(requests) == len(events) == tracker.prose_calls == 1


def test_collection_json_stops_at_complete_object_without_extra_continuations():
    with provider(('{"items": [', "length"), ('{"name":"书"}]}', "stop")) as (
        gen,
        requests,
        events,
    ):
        text = BaseExtractionService(gen.ai_client)._call_ai("extract", "test story")
    assert json.loads(text) == {"items": [{"name": "书"}]}
    assert len(requests) == len(events) == 2


def test_truncated_opt_out_is_reported_with_no_retry():
    with provider(('{"incomplete":', "length")) as (gen, requests, events):
        with pytest.raises(AIResponseTruncatedError):
            gen.generate_completion_json("secret", allow_truncation_recovery=False)
    assert len(requests) == len(events) == 1
    assert (events[0]["finish_reason"], events[0]["error_kind"]) == ("length", "truncated")


def test_no_extra_time_or_calls_after_absolute_deadline(monkeypatch):
    start = time.monotonic()
    with provider(("cut", "length")) as (gen, requests, _):

        def advance(_usage):
            monkeypatch.setattr(time, "monotonic", lambda: start + 10)

        with pytest.raises(TimeoutError):
            gen.ai_client.call("system", "user", request_deadline=start + 5, usage_callback=advance)
    assert len(requests) == 1


@pytest.mark.parametrize("bad_end", ["content_filter", None])
def test_unfinished_recovery_cannot_be_accepted(bad_end):
    with provider(("Before ", "length"), ("fragment.", bad_end)) as (gen, requests, _):
        with pytest.raises(AIResponseTruncatedError):
            gen.generate_completion("opening")
    assert len(requests) == 2


@pytest.fixture
def smoke_text():
    opening = (
        "On the last morning of winter, a traveler reached a sealed observatory. "
        "She brushed snow from the brass lock and held her lantern close. "
        "Inside the keyhole a star was turning, its light just bright enough "
        "to reveal a tiny inscription in her own handwriting. She knew that "
        "the words would fade the instant she read them aloud to herself."
    )
    continuation = "She closed her eyes. Behind the door a clock began to strike."
    options = json.dumps(
        {
            "options": [
                {
                    "text": "Read the inscription aloud.",
                    "effects": {"mood": 1},
                    "likely_choice": True,
                },
                {"text": "Wait for the clock to stop.", "effects": {"energy": 1}},
                {"text": "Trace the lock on your map.", "effects": {"knowledge": 1}},
            ]
        }
    )
    return opening, continuation, options, '{"ok":true,"items":["ready"]}'


@pytest.mark.parametrize("double_cut", [False, True])
def test_release_smoke_bounds_english_text_and_continues_the_actual_opening(double_cut, smoke_text):
    opening, continuation, options, structured = smoke_text
    opening_parts = (
        # The first cut is inside "traveler". The second includes the requested
        # four-word overlap and ends at a space, so the third needs no overlap.
        [(opening[:40], "length"), (opening[20:118], "length"), (opening[118:], "stop")]
        if double_cut
        else [(opening, "stop")]
    )
    with provider(
        *opening_parts,
        (continuation, "stop"),
        (options, "stop"),
        (structured, "stop"),
    ) as (gen, requests, events):
        details = _run_text_checks(gen)
    assert len(requests) == len(events) == len(opening_parts) + 3
    first = requests[0][0]["messages"][-1]["content"]
    second = requests[-3][0]["messages"][-1]["content"]
    if double_cut:
        assert requests[1][0]["messages"][-1]["content"].endswith("of winter, a travele")
    assert "60-90 words" in first and "40 words" in second
    assert opening in second
    assert [req["max_tokens"] for req, _ in requests[:-2]] == (
        [512, 768, 768, 256] if double_cut else [512, 256]
    )
    assert details["opening_words"] == len(opening.split())
    assert details["continuation_words"] == len(continuation.split())
    assert opening not in json.dumps(details)


@pytest.mark.parametrize(
    "invalid,reason",
    [
        ("door", "opening_topic"),
        ("observatorykeeper", "opening_topic"),
        ("unsealed", "opening_topic"),
        ("sealed letter", "opening_topic"),
        ("late topic", "opening_topic"),
        ("no traveler", "opening_topic"),
        ("word boundary", "opening_length"),
        ("too few", "opening_length"),
        ("too many", "opening_length"),
        ("unfinished", "opening_incomplete"),
    ],
)
def test_smoke_rechecks_the_revised_opening_before_using_it(smoke_text, invalid, reason):
    opening = smoke_text[0]
    rejected = {
        "door": opening.replace("sealed observatory", "iron door"),
        "observatorykeeper": opening.replace("observatory", "observatorykeeper"),
        "unsealed": opening.replace("sealed observatory", "open observatory"),
        "sealed letter": opening.replace("sealed observatory", "sealed letter at an open observatory"),
        "late topic": "The traveler stared. " + opening,
        "no traveler": opening.replace("traveler", "cat"),
        "word boundary": opening + " snow—ice" * 16 + ".",
        "too few": opening.replace("last morning", "morning"),
        "too many": opening + " The snow fell." * 11,
        "unfinished": opening.rstrip("."),
    }[invalid]
    with provider(*[(s, "stop") for s in (rejected, *smoke_text)]) as (gen, requests, events):
        details = _run_text_checks(gen)
    assert len(requests) == len(events) == 5
    assert details["opening_words"] == 60 and details["opening_topic_matched"]
    assert details["quality_retries"] == [reason]
    assert opening in requests[2][0]["messages"][-1]["content"]
    assert rejected not in requests[1][0]["messages"][-1]["content"]
    assert rejected not in json.dumps(details)


@pytest.mark.parametrize(
    "draft,reason",
    [
        ("She waited. " + "Snow " * 38 + "fell.", "continuation_length"),
        ("She waited. He listened", "continuation_incomplete"),
        ("Night fell.", "continuation_sentences"),
        ("She waited. Night fell. The stars rose.", "continuation_sentences"),
    ],
)
def test_smoke_repairs_only_the_out_of_contract_continuation(smoke_text, draft, reason):
    opening, continuation, options, structured = smoke_text
    parts = (opening, draft, continuation, options, structured)
    with provider(*[(s, "stop") for s in parts]) as (gen, requests, events):
        details = _run_text_checks(gen)
    assert len(requests) == len(events) == 5
    assert all(opening in req["messages"][-1]["content"] for req, _ in requests[1:3])
    assert details["continuation_words"] == 12 and details["quality_retries"] == [reason]


def test_smoke_rejects_repeated_off_topic_stops_before_generating_options(smoke_text):
    wrong = smoke_text[0].replace("sealed observatory", "iron door")
    parts = (wrong, wrong, *smoke_text[2:])
    with provider(*[(s, "stop") for s in parts]) as (gen, requests, events):
        with pytest.raises(ValueError, match="opening_topic") as exc:
            _run_text_checks(gen)
    assert wrong not in str(exc.value)
    assert len(requests) == len(events) == 2


def test_smoke_accepts_inclusive_upper_bounds_and_closing_quotes(smoke_text):
    opening, _, options, structured = smoke_text
    opening += " The snow fell." * 10
    continuation = "“" + "Go " * 18 + "now!” She " + "ran " * 19 + "home."
    with provider(
        (opening, "stop"), (continuation, "stop"), (options, "stop"), (structured, "stop")
    ) as (gen, requests, events):
        details = _run_text_checks(gen)
    assert (details["opening_words"], details["continuation_words"]) == (90, 40)
    assert not details["quality_retries"]
    assert len(requests) == len(events) == 4


def test_extraction_recovery_keeps_non_thinking_policy_and_language():
    with provider(('{"items": [', "length"), ("]}", "stop")) as (gen, requests, _):
        result = BaseExtractionService(gen.ai_client)._call_ai("extract", "chapter", language="en")
    assert json.loads(result) == {"items": []}
    assert all(req["thinking"] == {"type": "disabled"} for req, _ in requests)
    assert "Continue" in requests[-1][0]["messages"][-1]["content"]


def test_disabling_recovery_does_not_allow_partial_prose():
    set_feature("truncation_recovery", False)
    with provider(("a sentence.", "length")) as (gen, requests, events):
        with pytest.raises(AIResponseTruncatedError):
            gen.generate_completion("begin")
    assert len(requests) == len(events) == 1


def test_option_continuation_does_not_spend_prose_allowance():
    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "en"
    )
    tracker = GenerationCallTracker(replace(budget, option_call_limit=2))
    tracker.consume("option")
    with provider(('{"options":[', "length"), ("]}", "stop")) as (gen, requests, _):
        result = gen.ai_client.call("system", "choices", generation_tracker=tracker, language="en")
    assert json.loads(result) == {"options": []}
    assert tracker.option_calls == len(requests) == 2
    assert tracker.prose_calls == 0


def test_both_deadlines_must_bound_the_initial_and_recovery_http_timeout():
    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "en"
    )
    tracker = GenerationCallTracker(replace(budget, total_deadline_seconds=60))
    with provider(("The ", "length"), ("end.", "stop")) as (gen, requests, _):
        gen.story_gen._call_required_round_story(
            language="en",
            system_prompt="s",
            user_prompt="story",
            generation_tracker=tracker,
            request_timeout=30,
            request_deadline=time.monotonic() + 5,
        )
    assert len(requests) == 2
    assert all(0 < timeout <= 5 for _, timeout in requests)


def test_daily_round_never_publishes_an_exhausted_partial_candidate():
    from src.ai.story_exceptions import StoryGenerationFailure
    from src.game.daily_timeline import build_daily_timeline

    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "en"
    )
    chunks = []
    with provider(*[("Private unfinished draft. ", "length")] * budget.prose_call_limit) as (
        gen,
        requests,
        events,
    ):
        with pytest.raises(StoryGenerationFailure) as failure:
            gen.generate_round_event(
                player_state={
                    "week": 1,
                    "timeline": build_daily_timeline(start_date="2026-08-01", day_index=1),
                    "timeline_version": 2,
                    "day_history": [],
                },
                language="en",
                round_number=0,
                round_context="A traveler returns to the observatory.",
                character_settings={"name": "Ari"},
                stream_callback=chunks.append,
            )
    assert chunks == []
    assert len(requests) == failure.value.attempts_used == budget.prose_call_limit
    assert [event["finish_reason"] for event in events] == ["length"] * len(requests)
    assert all(event["operation"] == "round_generation" for event in events)
    assert all(not req.get("stream") for req, _ in requests)
    # The actual daily path resolves a budget even when the global unified
    # budget switch is off. All three words already count towards the minimum.
    assert "497 to 897 more words" in requests[1][0]["messages"][-1]["content"]
    assert "Private unfinished" not in str(failure.value)


@pytest.mark.parametrize("language", ["zh", "en"])
def test_daily_recovery_counts_the_entire_draft_across_two_cuts(language):
    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", language
    )
    tracker = GenerationCallTracker(budget)
    if language == "zh":
        first = "她把日志移到窗台"
        middle = "。她逐页查阅日志" * 100 + "，最后翻开泛黄的纸页"
        end = "，看到了日期。"
        echo, last_echo = first[-6:], middle[-6:]
        remaining, finish = "再写792至1392字", "本篇故事的篇幅已达标"
    else:
        first = "She moved the ledger"
        middle = " by the window." * 168 + " She found the"
        end = " date."
        echo, last_echo = first, "window. She found the"
        remaining, finish = "496 to 896 more words", "minimum story length is met"
    with provider((first, "length"), (echo + middle, "length"), (last_echo + end, "stop")) as (
        gen,
        requests,
        events,
    ):
        story = gen.story_gen._call_required_round_story(
            language=language,
            system_prompt="Writer",
            user_prompt="Daily scene",
            generation_tracker=tracker,
            max_tokens=240,
        )
    assert story == first + middle + end
    assert tracker.prose_calls == len(requests) == 3
    assert [body["max_tokens"] for body, _ in requests] == [240, 496, 496]
    assert [e["finish_reason"] for e in events] == ["length", "length", "stop"]
    assert requests[0][0]["messages"][0]["content"] == "Writer"
    for (body, _), hint in zip(requests[1:], (remaining, finish)):
        for message in body["messages"]:
            assert hint in message["content"]
            assert "[MUST]" in message["content"]
    closing = requests[-1][0]["messages"][-1]["content"]
    assert closing.endswith(last_echo)
    assert ("最多两句" if language == "zh" else "at most two sentences") in closing
    # A fragment from the final 500 characters alone looks like a new scene.
    assert first in closing


def test_round_recovery_caps_repeated_context_but_counts_all_saved_words():
    tracker = GenerationCallTracker(
        resolve_narrative_budget(
            NarrativeKind.ROUND, GenerationOperation.REGENERATE, "expert", "en"
        )
    )
    first = "Earlier. " + "Lighthouse. " * 1000
    with provider((first, "length"), ("The lamp went out.", "stop")) as (gen, requests, _):
        story = gen.story_gen._call_required_round_story(
            language="en", system_prompt="Writer", user_prompt="Finish", generation_tracker=tracker
        )
    prompt = requests[1][0]["messages"][-1]["content"]
    assert "Earlier." not in prompt and len(prompt) < 9000
    assert "1001 words already saved" in prompt
    assert story == first + "The lamp went out."


@pytest.mark.parametrize("restart", ["Log 10 of 12\n", "", "Log 9 of 12\n"])
def test_english_round_accepts_only_verifiable_longer_replays(restart):
    tracker = GenerationCallTracker(
        resolve_narrative_budget(
            NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "en"
        )
    )
    sentence = "What came after was this: a traveler walking down the road at noon,"
    saved = "The sky had cleared.\n\nLog 10 of 12\n" + sentence
    end = " carrying her old map."
    bad = restart.startswith("Log 9")
    parts = [(saved, "length"), (restart + sentence + end, "stop")]
    if bad:
        parts.append(("the road at noon," + end, "stop"))
    with provider(*parts) as (gen, requests, _):
        text = gen.story_gen._call_required_round_story(
            language="en", system_prompt="Writer", user_prompt="Diary", generation_tracker=tracker
        )
    assert text == saved + end
    assert tracker.prose_calls == len(requests) == (3 if bad else 2)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_echo_cut_spends_a_slot_without_repeating_or_losing_the_draft(language):
    tracker = GenerationCallTracker(
        resolve_narrative_budget(
            NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", language
        )
    )
    first = "She turned the key" if language == "en" else "她转动了钥匙"
    end = " slowly." if language == "en" else "，门开了。"
    with provider((first, "length"), (first, "length"), (first + end, "stop")) as (
        gen,
        requests,
        events,
    ):
        text = gen.story_gen._call_required_round_story(
            language=language,
            generation_tracker=tracker,
            system_prompt="System",
            user_prompt="Story",
            max_tokens=32,
        )
    assert text == first + end
    assert tracker.prose_calls == len(requests) == len(events) == 3
    assert requests[1][0]["messages"] == requests[2][0]["messages"]


@pytest.mark.parametrize("operation", [GenerationOperation.REWRITE, GenerationOperation.COMPRESS])
def test_daily_generation_guidance_does_not_change_editor_tasks(operation):
    budget = resolve_narrative_budget(
        NarrativeKind.ROUND, operation, "expert", "zh", original_length=900
    )
    tracker = GenerationCallTracker(budget)
    tracker.consume("prose")
    with provider(("她把日志移到窗台", "length"), ("上。", "stop")) as (gen, requests, _):
        text = gen.ai_client.call("Edit", "Text", generation_tracker=tracker, language="zh")
    assert text == "她把日志移到窗台上。"
    assert requests[1][0]["messages"][0]["content"] == "Edit"
    assert "原样抄" not in requests[1][0]["messages"][-1]["content"]


@pytest.mark.parametrize("reason", [None, "content_filter"])
@pytest.mark.parametrize("stream", [True, False])
def test_interrupted_initial_response_is_not_a_completed_story(stream, reason):
    with provider(("incomplete response", reason)) as (gen, requests, events):
        with pytest.raises(ValueError, match="finish"):
            gen.generate_completion("begin", stream_callback=(lambda _: None) if stream else None)
    assert len(requests) == len(events) == 1
    assert events[0]["outcome"] == "failure"
    assert events[0]["error_kind"] == "invalid_output"


def test_entity_recognition_delivers_the_parsed_model_output_after_two_cuts():
    from src.services.entity_recognition_service import (
        EntityRecognitionService,
        clear_entity_recognition_cache,
    )

    clear_entity_recognition_cache()
    try:
        with provider(
            ('{"items":[{"name":"黄铜钥', "length"),
            ('匙","description":"刻着北斗七星"}],"characters":', "length"),
            ('[],"landmarks":[]}', "stop"),
        ) as (gen, requests, events):
            result = EntityRecognitionService(gen.ai_client).recognize_from_history(
                round_history=[
                    {
                        "event_description": "她在天文台的台阶边捡起一把黄铜钥匙，仔细看了看钥匙上的星图。"
                    }
                ],
                existing_items=[],
                existing_characters=[],
                existing_landmarks=[],
                min_appearances=1,
                language="zh",
            )
        assert any(item.get("description") == "刻着北斗七星" for item in result["items"])
        assert [body["max_tokens"] for body, _ in requests] == [2048, 3072, 3072]
        assert [event["finish_reason"] for event in events] == ["length", "length", "stop"]
    finally:
        clear_entity_recognition_cache()


def test_recovery_keeps_usage_penalties_and_prompt_constraints():
    usage = []
    with provider(("First ", "length"), ("second.", "stop")) as (gen, requests, events):
        text = gen.ai_client.call(
            "story system",
            "Use first person.",
            language="en",
            usage_callback=usage.append,
            frequency_penalty=0.4,
            presence_penalty=0.3,
        )
    assert text == "First second."
    assert len(usage) == len(requests) == len(events) == 2
    assert [u.completion_tokens for u in usage] == [3, 3]
    for req, _ in requests:
        assert req["frequency_penalty"] == 0.4 and req["presence_penalty"] == 0.3
        assert req["messages"][0]["content"] == "story system"
        assert "Use first person." in req["messages"][1]["content"]


def test_appearance_json_only_constrains_the_first_response(monkeypatch):
    from src.ai.image_prompt_builder import DeepSeekPromptEnhancer

    with provider(
        ('{"facial_features":"圆', "length"),
        ('脸","hair_style":"', "length"),
        ('长发"}', "stop"),
    ) as (gen, requests, _):
        config = ("test-only", "https://test.invalid/v1", gen.ai_client.model)
        monkeypatch.setattr("src.ai.image_prompt_builder.get_scene_analyzer_config", lambda: config)
        monkeypatch.setitem(DeepSeekPromptEnhancer._clients, config, gen.ai_client)
        anchor = DeepSeekPromptEnhancer().generate_appearance_anchor("旅人", "背着画夹的旅人")
    assert len(requests) == 3
    assert requests[0][0]["response_format"] == {"type": "json_object"}
    assert all("response_format" not in body for body, _ in requests[1:])
    assert (anchor["facial_features"], anchor["hair_style"]) == ("圆脸", "长发")


@pytest.mark.parametrize("stream", [False, True])
def test_english_joins_use_a_verbatim_overlap_at_each_cut(stream):
    chunks = []
    with provider(
        ("Log 03 of 12\nI lit the", "length"),
        ("I lit the lantern and saw the observ", "length"),
        ("and saw the observatory.", "stop"),
    ) as (gen, requests, events):
        story = gen.generate_completion(
            "Describe the expedition.",
            language="en",
            stream_callback=chunks.append if stream else None,
        )
    assert story == "Log 03 of 12\nI lit the lantern and saw the observatory."
    assert len(requests) == len(events) == 3
    prompt = requests[1][0]["messages"][-1]["content"]
    assert prompt.endswith("I lit the") and prompt.count("I lit the") == 1
    assert requests[2][0]["messages"][-1]["content"].endswith("and saw the observ")
    if stream:
        assert "".join(chunks) == story


def test_an_ambiguous_unmarked_word_join_is_retried_within_the_same_budget():
    with provider(
        ("I lit the", "length"),
        ("lantern and looked up.", "stop"),
        ("I lit the lantern and looked up.", "stop"),
    ) as (gen, requests, _):
        story = gen.generate_completion("Write a diary.", language="en")
    assert story == "I lit the lantern and looked up."
    assert len(requests) == 3
    assert "thelantern" not in requests[-1][0]["messages"][-1]["content"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "anchor,missing,confirmed",
    [
        ("warm, and she listened.", "Nothing answered.", " The clock struck twelve."),
        ("she found the observ", "atory was silent.", "atory was locked."),
    ],
)
def test_retry_clarifies_a_missing_english_prefix_without_accepting_unverified_prose(
    stream, anchor, missing, confirmed
):
    # In the original 240-token opening, the model repeatedly started a new
    # sentence instead of repeating the four words ending in "listened.".
    prefix = "She passed the gate. " + anchor
    chunks = []
    with provider(
        (prefix, "length"), (missing, "stop"), (anchor + confirmed, "stop")
    ) as (gen, requests, events):
        story = gen.generate_completion(
            "Write a short opening.",
            system_prompt="A story writer.",
            language="en",
            thinking=False,
            max_tokens=240,
            stream_callback=chunks.append if stream else None,
        )
    assert story == prefix + confirmed
    if stream:
        assert "".join(chunks) == story
    assert [body["max_tokens"] for body, _ in requests] == [240, 496, 496]
    assert [e["continuation_index"] for e in events] == [0, 1, 2]
    systems = [body["messages"][0]["content"] for body, _ in requests]
    assert systems[:2] == ["A story writer."] * 2
    assert systems[2].startswith(systems[1])
    assert "character for character" in systems[2] and "ends a sentence" in systems[2]
    assert anchor not in systems[2]
    assert requests[-1][0]["messages"][-1]["content"].endswith(anchor)
    assert missing not in str(requests[-1][0]["messages"])


def test_english_retry_instruction_expires_on_the_next_verified_cut():
    tracker = GenerationCallTracker(
        resolve_narrative_budget(
            NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "en"
        )
    )
    with provider(
        ("She stood and waited.", "length"),
        ("No one came.", "stop"),
        ("She stood and waited. A pale light appeared", "length"),
        ("A pale light appeared overhead.", "stop"),
    ) as (gen, requests, _):
        story = gen.story_gen._call_required_round_story(
            system_prompt="Story",
            user_prompt="Describe the sky.",
            language="en",
            generation_tracker=tracker,
            max_tokens=240,
        )
    assert story == "She stood and waited. A pale light appeared overhead."
    assert tracker.prose_calls == len(requests) == 4
    systems = [body["messages"][0]["content"] for body, _ in requests]
    assert ["character for character" in s for s in systems] == [False, False, True, False]
    assert "written 4 words" in systems[2] and "written 8 words" in systems[3]


def test_an_echo_without_any_new_words_cannot_complete_the_draft():
    with provider(("I lit the", "length"), ("I lit the", "stop")) as (gen, requests, _):
        with pytest.raises(AIResponseTruncatedError):
            gen.generate_completion("Write a diary.", language="en")
    assert len(requests) == 2


def test_english_json_string_is_never_rewritten_as_a_prose_boundary():
    with provider(('{"id":"observ', "length"), ('atory"}', "stop")) as (gen, requests, _):
        text = gen.ai_client.call(
            "JSON only",
            "Return the id.",
            language="en",
            response_format={"type": "json_object"},
        )
    assert json.loads(text) == {"id": "observatory"}
    assert len(requests) == 2
    assert "response_format" not in requests[1][0]
    assert "copy" not in requests[1][0]["messages"][-1]["content"].lower()


def test_missing_english_overlap_cannot_start_an_unbounded_retry_chain():
    with provider(("I wrote zarl", "length"), *[("mek.", "stop")] * 3) as (gen, requests, events):
        with pytest.raises(AIResponseTruncatedError):
            gen.generate_completion("Complete the story.", language="en")
    assert len(requests) == len(events) == 4


def test_english_join_moves_neither_whitespace_nor_punctuation():
    with provider(("She said", "length"), ('She said, "Go."', "stop")) as (gen, _, _):
        assert gen.generate_completion("Tell a story.", language="en") == 'She said, "Go."'


@pytest.mark.parametrize(
    "prompt,prefix,bare,separator",
    [
        ("Tell a story.", "She opened example.", "com in her browser.", ""),
        ("Tell a story.", "She visited the U.", "S. last summer.", ""),
        ("Tell a story.", "The first log ended.", "She turned the page.", " "),
        ("Tell a story.", "The slat swung wide,", "and cold air poured out.", " "),
        ("Tell a story.", "She glanced at 12:", "30 on the clock.", ""),
        ("A traveler at the observatory.", "We reached the observ", "atory.", ""),
        ("Describe a traveler.", "Then a travele", "r arrived.", ""),
        ("She is nowhere to be found.", "They are now", "here.", " "),
        ("She was nowhere. He is now here.", "They are now", "here.", " "),
        ("Write about the observatory.", "On the fourth morning I left", "the observatory.", " "),
        ("Write about the observatory.", "I lit the", "lantern and ran.", " "),
        ("Write a story set in a castle.", "The light was dim. I went in", "side.", ""),
        ("Show her in the mirror.", "She saw her", "self.", ""),
        ("Write about the side of a hill.", "The visitors went in", "side.", ""),
    ],
)
def test_unmarked_joins_require_confirmation_even_for_familiar_words_and_punctuation(
    prompt, prefix, bare, separator
):
    overlap = " ".join(prefix.split()[-4:])
    confirmed = overlap + separator + bare
    with provider((prefix, "length"), (bare, "stop"), (confirmed, "stop")) as (
        gen,
        requests,
        events,
    ):
        story = gen.generate_completion(prompt, language="en")
    assert story == prefix + separator + bare
    assert len(requests) == len(events) == 3
    assert all(body["messages"][-1]["content"].endswith(overlap) for body, _ in requests[1:])


def test_an_ambiguous_continuation_is_not_sent_to_the_stream_before_confirmation():
    chunks = []
    with provider(
        ("We stood by the", "length"),
        ("gate in silence.", "stop"),
        ("We stood by the bridge.", "stop"),
    ) as (gen, requests, events):
        story = gen.generate_completion(
            "Describe the gate.", language="en", stream_callback=chunks.append
        )
    assert story == "".join(chunks) == "We stood by the bridge."
    assert len(requests) == len(events) == 3


@pytest.fixture
def opening_sse(monkeypatch):
    from functools import partial

    from src.api.routers import character
    from src.api.schemas import OpeningStoryRequest
    from src.game.character_creation import CharacterCreator

    set_feature("unified_narrative_budgets", True)
    monkeypatch.setattr(character, "_opening_story_cache", {})

    async def load(generator, language):
        # Replace only the client transport. Exercise the actual creator, worker,
        # SSE event stream, and the five-minute completion cache on both calls.
        monkeypatch.setattr(
            character, "CharacterCreator", partial(CharacterCreator, ai_generator=generator)
        )
        req = OpeningStoryRequest(
            character_settings={"era": {"year": 2026}},
            player_name="Mara",
            life_vision="Keep the lighthouse lit.",
            language=language,
        )
        response = await character.generate_opening_story(req)
        result = []
        async for frame in response.body_iterator:
            event, data = frame.strip().splitlines()
            if event in ("event: complete", "event: error"):
                assert not character._cache_lock.locked()
                assert not character._opening_story_cache[
                    character._build_opening_story_cache_key(req)
                ]["generating"]
            result.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
        return result

    return load


@pytest.mark.asyncio
@pytest.mark.parametrize("language,reason", [("en", None), ("en", "content_filter"), ("zh", None)])
async def test_opening_sse_does_not_cache_a_missing_or_abnormal_finish(
    opening_sse, language, reason
):
    fragment = "She opened the" if language == "en" else "她推开了"
    complete = "She opened the door." if language == "en" else "她推开了门。"
    with provider((fragment, reason), (complete, "stop")) as (gen, requests, events):
        interrupted = await opening_sse(gen, language)
        second = await opening_sse(gen, language)
    assert interrupted[-1][0] == "error"
    assert all(kind != "complete" for kind, _ in interrupted)
    assert second[-1] == ("complete", {"full_story": complete})
    assert len(requests) == len(events) == 2
    assert [e["outcome"] for e in events] == ["failure", "success"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "language,parts,expected",
    [
        (
            "en",
            ("I lit the", "I lit the lantern inside the observ", "lantern inside the observatory."),
            "I lit the lantern inside the observatory.",
        ),
        (
            "zh",
            ("我在灯塔", "里点亮了灯。", "轮船鸣笛回应。"),
            "我在灯塔里点亮了灯。轮船鸣笛回应。",
        ),
    ],
)
async def test_opening_sse_recovers_twice_and_replays_only_the_completed_story(
    opening_sse, language, parts, expected
):
    with provider((parts[0], "length"), (parts[1], "length"), (parts[2], "stop")) as (
        gen,
        requests,
        events,
    ):
        result = await opening_sse(gen, language)
        replay = await opening_sse(gen, language)
    assert result[-1] == replay[-1] == ("complete", {"full_story": expected})
    assert "".join(s for k, s in result if k == "story") == expected
    assert replay[0] == ("status", {"phase": "cached"})
    assert [body.get("stream", False) for body, _ in requests] == [True, False, False]
    assert [body["max_tokens"] for body, _ in requests] == [1024, 1536, 1536]
    assert all(body["thinking"] == {"type": "disabled"} for body, _ in requests)
    assert [e["continuation_index"] for e in events] == [0, 1, 2]
    assert [e["finish_reason"] for e in events] == ["length", "length", "stop"]
    prompts = [body["messages"][-1]["content"] for body, _ in requests]
    if language == "en":
        assert "347 more words" in prompts[1] and "343 more words" in prompts[2]
        assert prompts[2].endswith("lantern inside the observ")
    else:
        assert "最多再写496字" in prompts[1] and "最多再写490字" in prompts[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "language,part,end,hint",
    [
        ("en", "Light " * 355, "fades.", "Finish the current sentence"),
        ("zh", "灯" * 505, "熄灭了。", "只收完当前句"),
    ],
    ids=["en", "zh"],
)
async def test_opening_recovery_counts_the_whole_draft_beyond_the_excerpt(
    opening_sse, language, part, end, hint
):
    fixed = "The light fades." if language == "en" else "灯熄灭了。"
    with provider((part, "length"), (end, "stop"), (fixed, "stop")) as (gen, requests, events):
        response = await opening_sse(gen, language)
        cached = await opening_sse(gen, language)
    assert response[-1] == cached[-1] == ("complete", {"full_story": fixed})
    assert "".join(s for k, s in response if k == "story") == fixed
    assert hint in requests[1][0]["messages"][-1]["content"]
    assert ("356" if language == "en" else "509") in requests[2][0]["messages"][-1]["content"]
    assert len(requests) == len(events) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_legacy_opening_only_streams_and_caches_in_range_content(opening_sse, language):
    set_feature("unified_narrative_budgets", False)
    fixed = ("Lights faded. " * 200).strip() if language == "en" else "灯灭了。" * 100
    overflow = ("Cold. " if language == "en" else "夜") + fixed
    with provider((overflow, "stop"), (fixed, "stop")) as (gen, requests, _):
        result = await opening_sse(gen, language)
        cached = await opening_sse(gen, language)
    assert result[-1] == cached[-1] == ("complete", {"full_story": fixed})
    assert "".join(s for k, s in result if k == "story") == fixed
    assert cached[0][1]["phase"] == "cached"
    assert len(requests) == 2 and all(req["max_tokens"] == 4096 for req, _ in requests)
    assert "401" in requests[1][0]["messages"][-1]["content"]


def _opening_response(*pieces):
    """A single real SDK stream can show an intro before the oversized tail arrives."""
    frames = []
    for i, piece in enumerate(pieces):
        choice = {"index": 0, "delta": {"content": piece}, "finish_reason": "stop" if i == len(pieces) - 1 else None}
        frames.append("data: " + json.dumps({"choices": [choice]}) + "\n\n")
    return httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, text="".join(frames) + "data: [DONE]\n\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.parametrize("second", ["oversized", "same", "changed", "both"])
async def test_opening_rechecks_each_revision_against_length_and_visible_prefix(
    opening_sse, caplog, language, unified, second
):
    from src.ai.budgets import measure_narrative_length, resolve_scene_budget

    set_feature("unified_narrative_budgets", unified)
    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", language)
    intro, other = ("海风吹来。", "她关上门。") if language == "zh" else ("Wind rose.", "Mara stopped.")
    filler = "星" if language == "zh" else " star"

    def draft(prefix, length):
        return prefix + filler * (length - measure_narrative_length(prefix + ".", language)) + "."

    initial = draft(intro, max(budget.length.target_max + 25, 525))
    revised = {
        "same": initial,
        "oversized": draft(intro, budget.length.target_max + 89),
        "changed": draft(other, budget.length.target_max),
        "both": draft(other, budget.length.target_max + 1),
    }[second]
    accepted = draft(intro, budget.length.target_max)
    with caplog.at_level("INFO", logger="diagnostic"), provider(
        _opening_response(intro, initial[len(intro):]), (revised, "stop"), (accepted, "stop")
    ) as (gen, requests, events):
        frames = await opening_sse(gen, language)
        replay = await opening_sse(gen, language)
    assert frames[-1] == replay[-1] == ("complete", {"full_story": accepted})
    assert [s for k, s in frames if k == "story"] == [intro, accepted[len(intro):]]
    assert replay[0] == ("status", {"phase": "cached"})
    assert len(requests) == len(events) == 3
    assert all(req["stream"] and req["max_tokens"] == budget.max_output_tokens for req, _ in requests)
    prompt = requests[-1][0]["messages"][-1]["content"]
    assert prompt.endswith(intro) and revised in prompt
    if second != "changed":
        assert str(measure_narrative_length(revised, language)) in prompt
    diagnostics = [r.event_data for r in caplog.records if getattr(r, "phase", "") == "opening"]
    flags = [set(d["finding_codes"]) for d in diagnostics if d["outcome"] == "rejected"]
    expected = {"story_too_long"} if second != "changed" else set()
    if second in ("changed", "both"):
        expected.add("opening_preview_changed")
    assert flags == [{"story_too_long"}, expected]
    assert all(intro not in str(d) and other not in str(d) for d in diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize("quality,limit", [("fast", 2), ("expert", 5)])
@pytest.mark.parametrize("reason", ["length", "preview"])
async def test_opening_failed_revisions_never_publish_or_cache_a_bad_result(opening_sse, quality, limit, reason):
    set_feature("unified_narrative_budgets", False)
    intro = "港口起雾了。"
    first = _opening_response(intro, "星" * 519 + "。")
    failed = [
        (intro + "云" * (490 - i) + "。" if reason == "length" else "另一个开头。" + "星" * i + "。", "stop")
        for i in range(1, limit)
    ]
    with provider(first, *failed, ("雾散了。", "stop")) as (gen, requests, _):
        gen.quality_level = quality
        frames = await opening_sse(gen, "zh")
        assert len(requests) == limit
        assert frames[-1][0] == "error" and not any(k == "complete" for k, _ in frames)
        assert [s for k, s in frames if k == "story"] == [intro]
        fresh = await opening_sse(gen, "zh")
    assert fresh[0] == ("status", {"phase": "preparing"})
    assert fresh[-1] == ("complete", {"full_story": "雾散了。"})
    assert len(requests) == limit + 1


@pytest.mark.asyncio
async def test_opening_uses_only_the_budget_left_after_a_cut_and_multiple_edits(opening_sse):
    set_feature("unified_narrative_budgets", False)
    with provider(
        ("灯" * 450, "length"), ("熄灭了。", "stop"),
        ("潮" * 437 + "。", "stop"), ("风" * 417 + "。", "stop"), ("天亮了。", "stop"),
    ) as (gen, requests, events):
        frames = await opening_sse(gen, "zh")
        replay = await opening_sse(gen, "zh")
    assert frames[-1] == replay[-1] == ("complete", {"full_story": "天亮了。"})
    assert [s for k, s in frames if k == "story"] == ["天亮了。"]
    assert len(requests) == len(events) == 5
    assert [e["finish_reason"] for e in events] == ["length", "stop", "stop", "stop", "stop"]


@pytest.mark.asyncio
async def test_overlong_opening_after_a_cut_cannot_escape_fast_budget_or_enter_cache(opening_sse):
    with provider(("Rain fell. " * 175, "length"), ("Dawn.", "stop"), ("Day broke.", "stop")) as (
        gen, requests, _,
    ):
        gen.quality_level = "fast"
        result = await opening_sse(gen, "en")
        assert result[-1][0] == "error" and len(requests) == 2
        assert all(kind not in {"complete", "story"} for kind, _ in result)
        fresh = await opening_sse(gen, "en")
        assert fresh[-1] == ("complete", {"full_story": "Day broke."})
        assert len(requests) == 3


@pytest.mark.asyncio
async def test_opening_sse_exhaustion_does_not_cache_or_complete_a_fragment(opening_sse):
    with provider(*[("Not finished. ", "length")] * 4, ("All done.", "stop")) as (
        gen,
        requests,
        events,
    ):
        first = await opening_sse(gen, "en")
        assert len(requests) == 4
        second = await opening_sse(gen, "en")
    assert first[-1][0] == "error" and all(kind != "complete" for kind, _ in first)
    assert [text for kind, text in first if kind == "story"] == ["Not finished."]
    assert second[-1] == ("complete", {"full_story": "All done."})
    assert len(requests) == len(events) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "content_filter"])
async def test_opening_cache_rejects_an_unfinished_raw_stream_from_a_legacy_creator(
    monkeypatch, opening_sse, reason
):
    from types import SimpleNamespace

    from src.game.character_creation import CharacterCreator

    delta = SimpleNamespace(content="The lamp went")
    choice = SimpleNamespace(delta=delta, finish_reason=reason)
    monkeypatch.setattr(
        CharacterCreator,
        "generate_opening_story",
        lambda *args, **kwargs: iter([SimpleNamespace(choices=[choice])]),
    )
    with provider() as (gen, requests, _):
        interrupted = await opening_sse(gen, "en")
        assert interrupted[-1][0] == "error"
        assert all(kind != "complete" for kind, _ in interrupted)
        assert (await opening_sse(gen, "en"))[0] == ("status", {"phase": "preparing"})
        assert not requests


@pytest.mark.asyncio
async def test_opening_sse_keeps_the_local_fallback_on_initial_provider_outage(opening_sse):
    set_feature("model_fallback", False)
    unavailable = httpx.Response(503, json={"error": {"message": "private provider data"}})
    with provider(unavailable) as (gen, requests, events):
        result = await opening_sse(gen, "en")
    assert result[-1][0] == "complete"
    assert "Mara stands at a crossroads" in result[-1][1]["full_story"]
    assert "private provider data" not in str(result)
    assert len(requests) == len(events) == 1
    assert events[0]["outcome"] == "failure"


@pytest.mark.asyncio
async def test_opening_sse_never_appends_fallback_or_exposes_errors_after_partial_output(
    opening_sse,
):
    set_feature("model_fallback", False)
    unavailable = httpx.Response(503, json={"error": {"message": "private provider data"}})
    with provider(("The door ", "length"), unavailable, ("A complete opening.", "stop")) as (
        gen,
        requests,
        _,
    ):
        result = await opening_sse(gen, "en")
        replay = await opening_sse(gen, "en")
    assert result[-1][0] == "error"
    # No complete sentence was safe to preview before the provider stopped.
    assert [text for kind, text in result if kind == "story"] == []
    assert "private provider data" not in str(result)
    assert replay[-1] == ("complete", {"full_story": "A complete opening."})
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_opening_sse_tracks_the_fast_prose_budget_across_continuations(opening_sse):
    with provider(("A draft ", "length"), ("keeps going ", "length")) as (gen, requests, events):
        gen.quality_level = "fast"
        response = await opening_sse(gen, "en")
    assert response[-1][0] == "error"
    assert all(kind != "complete" for kind, _ in response)
    assert [e["continuation_index"] for e in events] == [0, 1]
    assert len(requests) == 2
    assert all(timeout <= 60 for _, timeout in requests)


@pytest.mark.asyncio
async def test_opening_sse_recovers_with_unified_budgets_disabled(opening_sse):
    set_feature("unified_narrative_budgets", False)
    with provider(("Turn the", "length"), ("Turn the key.", "stop")) as (gen, requests, events):
        response = await opening_sse(gen, "en")
    assert response[-1] == ("complete", {"full_story": "Turn the key."})
    assert [body["max_tokens"] for body, _ in requests] == [4096, 6144]
    assert [e["finish_reason"] for e in events] == ["length", "stop"]


@pytest.mark.parametrize("stream", [False, True])
def test_english_json_requires_a_confirmed_join_in_a_description(stream):
    # Real response: both naive concatenation and the correct join parse as JSON.
    chunks = []
    prefix = '{"name":"Mara","appearance":"A scar across her left'
    with provider(
        (prefix, "length"),
        ('brow, and steady gray eyes."}', "stop"),
        ('scar across her left brow, and steady gray eyes."}', "stop"),
    ) as (gen, requests, events):
        text = gen.ai_client.call(
            "Return JSON without markdown.",
            "Describe Mara.",
            language="en",
            response_format={"type": "json_object"},
            stream_callback=chunks.append if stream else None,
        )
    assert json.loads(text)["appearance"] == "A scar across her left brow, and steady gray eyes."
    assert len(requests) == len(events) == 3
    assert requests[0][0]["response_format"] == {"type": "json_object"}
    for body, _ in requests[1:]:
        assert "response_format" not in body
        assert body["messages"][0]["content"] == "Return JSON without markdown."
        assert body["messages"][-1]["content"].endswith("scar across her left")
    if stream:
        assert "".join(chunks) == text


def test_english_json_story_survives_two_cuts_through_custom_choice_service():
    from src.game.story_service import StoryService

    with provider(
        ('{"effects":{"energy":-1},"story_continuation":"The', "length"),
        ("The traveler lifted the lantern at the observ", "length"),
        ('lantern at the observatory."}', "stop"),
    ) as (gen, requests, events):
        result = StoryService(gen, language="en").generate_custom_choice_result(
            "The door is dark.", "Raise the lantern."
        )
    assert result == {
        "effects": {"energy": -1},
        "story_continuation": "The traveler lifted the lantern at the observatory.",
    }
    assert len(requests) == len(events) == 3
    assert all("Continue" in body["messages"][-1]["content"] for body, _ in requests[1:])
    assert all(body["thinking"] == {"type": "disabled"} for body, _ in requests)
    assert requests[1][0]["messages"][-1]["content"].endswith("The")
    assert requests[2][0]["messages"][-1]["content"].endswith("lantern at the observ")


@pytest.mark.parametrize("language", ["en", "zh"])
def test_custom_choice_closes_the_same_json_object_including_escaped_dialogue(language):
    from src.game.story_service import StoryService

    start, end = ("She called ", '"Safe!"') if language == "en" else ("她喊", '"安全了！"')
    prefix = '{"story_continuation":"' + start
    effects = {"energy": -3, "mood": 5, "knowledge": 2}
    suffix = json.dumps(end, ensure_ascii=False)[1:] + ',"effects":' + json.dumps(effects) + "}"
    with provider((prefix, "length"), (suffix, "stop")) as (gen, requests, events):
        result = StoryService(gen, language=language).generate_custom_choice_result(
            "A light.", "Signal."
        )
    assert result == {"story_continuation": start + end, "effects": effects}
    assert len(requests) == len(events) == 2
    instruction = requests[1][0]["messages"][-1]["content"]
    assert "JSON" in instruction and r"\"" in instruction and r"\n" in instruction
    assert all(body["thinking"] == {"type": "disabled"} for body, _ in requests)


@pytest.mark.parametrize("path", ["prose", "effects", "decision", "consistency"])
def test_post_choice_providers_reserve_the_output_for_content(path, monkeypatch):
    from src.ai.consistency_validator import (
        ConsistencyIssue,
        ConsistencyValidator,
        ValidationResult,
    )
    from src.game.decisions import process_decision
    from src.game.state import PlayerState
    from src.game.story_service import StoryService

    draft = ("She lit the", "length")
    final = ("She lit the lamp.", "stop")
    parts = [draft, final]
    if path == "effects":
        parts = [('{"energy":-3,', "length"), ('"mood":5,"knowledge":2}', "stop")]
    if path == "consistency":
        parts.insert(0, ("The lamp stayed dark.", "stop"))
        monkeypatch.setattr(
            ConsistencyValidator,
            "validate_story",
            lambda *_a, **_kw: ValidationResult(passed=True)
            if _kw["story_text"] == "She lit the lamp." else ValidationResult(
                passed=False,
                issues=[ConsistencyIssue("causal", "CRITICAL", "Unlit lamp", "Light it")],
                fix_instructions="Light the lamp.",
            ),
        )
    with provider(*parts) as (gen, requests, events):
        service = StoryService(gen, language="en")
        if path == "effects":
            assert service.generate_custom_choice_effects("Dark.", "Light it.") == {
                "energy": -3,
                "mood": 5,
                "knowledge": 2,
            }
        elif path == "decision":
            result = process_decision(
                PlayerState(week=3), "Dark.", 0, [{"text": "Light it."}], ai_generator=gen
            )
            assert result["result_text"] == "She lit the lamp."
        else:
            chunks = []
            story = service.generate_story_continuation(
                "Dark.",
                "Light it.",
                {},
                stream_callback=chunks.append,
                player_state={"week": 3} if path == "consistency" else None,
            )
            assert story == "She lit the lamp."
            assert "".join(chunks).endswith(story)
    assert len(requests) == len(events) == len(parts)
    assert all(body["thinking"] == {"type": "disabled"} for body, _ in requests)


def test_choice_does_not_send_deepseek_options_to_other_providers():
    from src.game.story_service import StoryService

    with provider(("A light.", "stop")) as (gen, requests, _):
        gen.ai_client.model = "other-provider"
        assert (
            StoryService(gen, language="en").generate_story_continuation("Dark.", "Light it.", {})
            == "A light."
        )
    assert requests[0][0]["model"] == "other-provider"
    assert "thinking" not in requests[0][0]


def test_recovered_custom_story_keeps_nautical_language_without_regenerating():
    from src.game.story_service import StoryService

    with provider(
        ('{"story_continuation":"The signal meant turn to port. She checked the', "length"),
        (
            '{"story_continuation":"port. She checked the fuel level. Her signal could save lives. '
            'All was quiet, save for the waves.","effects":{"energy":-3,"mood":5,"knowledge":2}}',
            "stop",
        ),
    ) as (gen, requests, events):
        result = StoryService(gen, language="en").generate_custom_choice_result(
            "A boat approaches the reef.", "Signal with the emergency lamp."
        )
    assert result["story_continuation"] == (
        "The signal meant turn to port. She checked the fuel level. Her signal could save lives. "
        "All was quiet, save for the waves."
    )
    assert result["effects"] == {"energy": -3, "mood": 5, "knowledge": 2}
    assert len(requests) == len(events) == 2


@pytest.mark.parametrize("language", ["zh", "en"])
def test_choice_recovery_only_finishes_the_remaining_scene(language):
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", True)
    zh = language == "zh"
    first = "她把日志移到窗台" if zh else "She moved the ledger"
    echo = "日志移到窗台" if zh else first
    middle = (
        "，她逐页检查。" * 83 + "最后翻开泛黄的纸页"
        if zh
        else " by the window." * 96 + " She found the"
    )
    end = "，发现了日期。" if zh else " date."
    last_echo = "开泛黄的纸页" if zh else "window. She found the"
    chunks = []
    with provider((first, "length"), (echo + middle, "length"), (last_echo + end, "stop")) as (
        gen,
        requests,
        events,
    ):
        result = StoryService(gen, language=language).generate_story_continuation(
            "A wet ledger.", "Dry it.", {}, stream_callback=chunks.append
        )
    assert "".join(chunks) == first + middle + end
    assert result.endswith(end)
    assert len(requests) == len(events) == 3
    first_hint, final_hint = (
        ("最多再写692字", "只收完当前句")
        if zh
        else ("446 more words", "Finish the current sentence")
    )
    for (body, _), hint in zip(requests[1:], (first_hint, final_hint)):
        assert hint in body["messages"][0]["content"]
        assert hint in body["messages"][-1]["content"]
    assert requests[-1][0]["messages"][-1]["content"].endswith(last_echo)


@pytest.mark.parametrize("kind", [NarrativeKind.CONTINUATION, NarrativeKind.ROUND])
@pytest.mark.parametrize("category", ["prose", "validation", "option"])
def test_prose_guidance_does_not_apply_to_structured_or_nonprose_calls(category, kind):
    budget = resolve_narrative_budget(kind, GenerationOperation.GENERATE, "expert", "zh")
    tracker = GenerationCallTracker(replace(budget, validation_call_limit=2, option_call_limit=2))
    tracker.consume(category)
    head = '{"summary":"这是一行测试文字' if category == "prose" else "这是一行测试文字"
    end = '。"}' if category == "prose" else "。"
    with provider((head, "length"), (end, "stop")) as (gen, requests, _):
        text = gen.ai_client.call("System", "Check", generation_tracker=tracker, language="zh")
    assert text == head + end
    assert requests[1][0]["messages"][0]["content"] == "System"
    assert "最多再写" not in requests[1][0]["messages"][-1]["content"]
    assert tracker.total_calls == 2


def test_chinese_choice_requires_confirmation_of_a_short_echo_across_punctuation():
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", True)
    chunks = []
    with provider(
        ("她摸出一小卷防水布，像是", "length"),
        ("像是包着什么东西。", "stop"),
        ("防水布，像是包着一把钥匙。", "stop"),
    ) as (gen, requests, _):
        result = StoryService(gen, language="zh").generate_story_continuation(
            "窗台上放着一本日志。", "检查窗台。", {}, stream_callback=chunks.append
        )
    assert "".join(chunks) == result == "她摸出一小卷防水布，像是包着一把钥匙。"
    assert len(requests) == 3
    assert all(r["messages"][-1]["content"].endswith("防水布，像是") for r, _ in requests[1:])


@pytest.mark.parametrize(
    "language,previous,anchor,ending",
    [
        ("en", r"Beyond the rocks.\n\n", "She grabs the", " lamp."),
        ("en", "By the pier ", "she grabs the l", "amp."),
        ("zh", r"天黑了。\n\n", "她点亮", "了灯。"),
    ],
)
def test_story_continuation_recovers_a_json_object_at_a_verified_paragraph_boundary(
    language, previous, anchor, ending
):
    prefix = '{\n  "story_continuation": "' + previous + anchor
    response = json.dumps(
        {"story_continuation": anchor + ending, "effects": {"energy": -3}},
        ensure_ascii=False,
    )
    with provider((prefix, "length"), (response, "stop")) as (gen, requests, _):
        result = gen.generate_completion_json("The harbor.", language=language)
    assert result == {
        "story_continuation": previous.replace(r"\n", "\n") + anchor + ending,
        "effects": {"energy": -3},
    }
    instruction = requests[1][0]["messages"][-1]["content"]
    assert instruction.endswith('{"story_continuation":"' + anchor)
    assert instruction.count(anchor) == 1
    assert len(requests) == 2


@pytest.mark.parametrize("fence", ["", "```json\n"])
def test_recovery_rejects_duplicate_json_fields_instead_of_overwriting_effects(fence):
    close = "\n" + "```" if fence else ""
    with provider(
        (fence + '{"effects":{"energy":-1},"story_continuation":"She saw the', "length"),
        ('She saw the reef.","effects":{"energy":12}}' + close, "stop"),
        ('She saw the light."}' + close, "stop"),
    ) as (gen, requests, events):
        result = gen.generate_completion_json("The harbor.", language="en")
    assert result == {"effects": {"energy": -1}, "story_continuation": "She saw the light."}
    assert len(requests) == len(events) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", ["（接上文） 墙角斜靠着一块褪色的", "着一块褪色的"])
async def test_chinese_opening_removes_only_a_verified_replay(opening_sse, repeat):
    with provider(
        ("她走进值班室。墙角斜靠着一块褪色的", "length"),
        (repeat + "木牌。", "stop"),
    ) as (gen, requests, _):
        result = await opening_sse(gen, "zh")
    expected = "她走进值班室。墙角斜靠着一块褪色的木牌。"
    assert result[-1] == ("complete", {"full_story": expected})
    assert "".join(s for k, s in result if k == "story") == expected
    assert len(requests) == 2
    assert requests[1][0]["messages"][-1]["content"].endswith("着一块褪色的")


def test_invalid_json_at_stop_retries_from_last_good_fragment_without_streaming_bad_text():
    prefix = r'{"story_continuation":"She entered the tower.\n'
    replay = r'{"story_continuation":"She entered the tower.\n'
    chunks = []
    with provider(
        (prefix, "length"),
        (replay + 'Raw\nline break."}', "stop"),
        (replay + 'The lamp was lit.","effects":{"energy":-1}}', "stop"),
    ) as (gen, requests, events):
        result = gen.ai_client.call(
            "JSON only", "The harbor", language="en", stream_callback=chunks.append
        )
    assert result == "".join(chunks)
    assert json.loads(result) == {
        "story_continuation": "She entered the tower.\nThe lamp was lit.",
        "effects": {"energy": -1},
    }
    assert len(requests) == len(events) == 3
    assert all(body["messages"][-1]["content"].endswith(replay) for body, _ in requests[1:])


@pytest.mark.parametrize(
    "prefix",
    [
        '{"options":[{"text":"',
        '{"items":["first","',
        '["',
        '{"quoted":"He said \\"turn left\\".","description":"',
        '[[{"description":"',
    ],
)
def test_json_join_only_repeats_the_active_value(prefix):
    from src.ai.truncation_recovery import TruncationRecovery

    prompt = TruncationRecovery().build_continuation_prompt(
        "Return JSON.", prefix + "I lit the", language="en"
    )
    assert prompt.endswith("\nI lit the")
    assert prompt.count("I lit the") == 1
    assert prefix in prompt


@pytest.mark.parametrize(
    "prefix,suffix,expected",
    [
        ('{"new', '_key":"value"}', {"new_key": "value"}),
        ('{"name":"Mara","other', '_key":0}', {"name": "Mara", "other_key": 0}),
        ('{"user_id":"tra', 'veler"}', {"user_id": "traveler"}),
        ('{"text":"Hello ', 'world."}', {"text": "Hello world."}),
        ('{"points":1', '0}', {"points": 10}),
        ('{"ok":tr', 'ue}', {"ok": True}),
        ('{"text":"She said \\', '"Hi!\\""}', {"text": 'She said "Hi!"'}),
        ('{"text":"The caf\\u00', 'e9."}', {"text": "The café."}),
        ('{"story":"All done."', '}', {"story": "All done."}),
    ],
)
def test_json_syntax_escapes_and_identifiers_keep_their_raw_suffix(prefix, suffix, expected):
    with provider((prefix, "length"), (suffix, "stop")) as (gen, requests, events):
        text = gen.ai_client.call("Return JSON.", "Continue.", language="en")
    assert text == prefix + suffix and json.loads(text) == expected
    assert len(requests) == len(events) == 2


def test_json_continuation_language_reaches_fenced_options_and_preserves_escapes():
    fence = "```"
    with provider(
        (fence + 'json\n{"text":"She said \\"Turn the', "length"),
        ('She said \\"Turn the key.\\""}\n' + fence, "stop"),
    ) as (gen, requests, _):
        payload = gen.generate_completion_json("Give advice.", language="en")
    assert payload == {"text": 'She said "Turn the key."'}
    assert requests[1][0]["messages"][-1]["content"].endswith('She said \\"Turn the')


@pytest.mark.parametrize(
    "echo",
    [
        '{"story_continuation":"For forty years he waited until the lamp went out.',
        '{"story_continuation":"until the lamp went out.',
        'until the lamp went out.',
    ],
)
def test_json_recovery_accepts_only_matching_replays(echo):
    prefix = '{"story_continuation":"For forty years he waited until the lamp went'
    end = '","effects":{"energy":-1}}'
    with provider((prefix, "length"), (echo + end, "stop")) as (gen, requests, _):
        result = gen.generate_completion_json("A lighthouse.", language="en")
    assert result == {
        "story_continuation": "For forty years he waited until the lamp went out.",
        "effects": {"energy": -1},
    }
    assert len(requests) == 2


def test_json_recovery_rejects_rewritten_fields_even_after_whitespace():
    with provider(
        ('{"id":1,"text":"She waited at the', "length"),
        ('\n{"id":2,"text":"She waited at the pier."}', "stop"),
        ('She waited at the harbor."}', "stop"),
    ) as (gen, requests, _):
        result = gen.generate_completion_json("The harbor.", language="en")
    assert result == {"id": 1, "text": "She waited at the harbor."}
    assert len(requests) == 3


@pytest.mark.parametrize("ending", ['"}', '", "effects": {}}'])
def test_json_continuation_can_close_a_value_without_another_word(ending):
    prefix = '{"story_continuation":"The lighthouse was dark.'
    with provider((prefix, "length"), (ending, "stop")) as (gen, requests, _):
        result = gen.generate_completion_json("A lighthouse.", language="en")
    assert result == json.loads(prefix + ending)
    assert len(requests) == 2


def test_relationship_summary_confirms_an_english_word_boundary():
    from src.game.character_creation import CharacterCreator

    with provider(
        ('{"relationships_description":"Mara is the lighthouse', "length"),
        ('Mara is the lighthouse keeper."}', "stop"),
    ) as (gen, requests, _):
        summary = CharacterCreator(ai_generator=gen, language="en").generate_relationships_summary(
            "Ari", "Light the lamps.", {}, [{"name": "Mara", "role": "friend"}]
        )
    assert summary == "Mara is the lighthouse keeper."
    assert requests[1][0]["messages"][-1]["content"].endswith("Mara is the lighthouse")


@pytest.mark.asyncio
async def test_opening_cache_rechecks_limits_after_switching_config(opening_sse):
    set_feature("unified_narrative_budgets", False)
    old = ("Rain fell. " * 192).strip()
    with provider((old, "stop"), ("Mara rested.", "stop")) as (gen, requests, _):
        legacy = await opening_sse(gen, "en")
        assert legacy[-1][1]["full_story"] == old
        set_feature("unified_narrative_budgets", True)
        result = await opening_sse(gen, "en")
        assert result[-1] == ("complete", {"full_story": "Mara rested."})
        assert len(requests) == 2


@pytest.mark.asyncio
async def test_oversized_local_opening_never_enters_the_replay_cache(monkeypatch, opening_sse):
    from src.game.character_creation import CharacterCreator

    monkeypatch.setattr(
        CharacterCreator, "generate_opening_story", lambda *_a, **_kw: iter(["Rain. " * 351])
    )
    with provider() as (gen, requests, _):
        result = await opening_sse(gen, "en")
        assert result[-1][0] == "error"
        assert all(kind not in {"story", "complete"} for kind, _ in result)
        assert (await opening_sse(gen, "en"))[0] == ("status", {"phase": "preparing"})
    assert not requests


def test_short_story_continuation_leaves_headroom_before_its_hard_limit(smoke_text):
    with provider(*[(reply, "stop") for reply in smoke_text]) as (gen, requests, _):
        _run_text_checks(gen)
    instruction = requests[1][0]["messages"][-1]["content"]
    assert "12 words per sentence" in instruction and "at most 40 words" in instruction
    assert instruction.endswith(smoke_text[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_second_opening_cut_requests_a_sentence_end_not_another_opening(opening_sse, language):
    set_feature("unified_narrative_budgets", False)
    if language == "en":
        intro = "The clock started. " + "Rain. " * 77
        middle = "Wind. " * 287 + "The key finally fit"
        anchor, end = "The key finally fit", " the lock."
        measured, goal, finish = "371 words", "220", "Finish the current sentence"
        first_line = "The clock started."
    else:
        intro = "钟声响起。" + "雨" * 74 + "。"
        middle = "风" * 284 + "。她终于打开了"
        anchor, end = "她终于打开了", "门。"
        measured, goal, finish = "371字", "220", "只收完当前句"
        first_line = "钟声响起。"
    expected = intro + middle + end
    with provider((intro, "length"), (middle, "length"), (anchor + end, "stop")) as (
        gen, requests, events,
    ):
        result = await opening_sse(gen, language)
        replay = await opening_sse(gen, language)
    assert result[-1] == replay[-1] == ("complete", {"full_story": expected})
    assert "".join(s for k, s in result if k == "story") == expected
    assert replay[0] == ("status", {"phase": "cached"})
    assert len(events) == len(requests) == 3
    for message in requests[1][0]["messages"]:
        assert goal in message["content"] and "[MUST]" in message["content"]
    for message in requests[2][0]["messages"]:
        assert measured in message["content"] and finish in message["content"]
        assert "then keep writing" not in message["content"]
    context = requests[-1][0]["messages"][-1]["content"]
    assert first_line in context and context.endswith(anchor)
    system = requests[-1][0]["messages"][0]["content"]
    assert first_line not in system
    if language == "en":
        assert "MUST start with an exact copy" in system and anchor not in system
        assert "First copy this exact line, then finish that sentence." in context
        assert "overlap" not in context


@pytest.mark.parametrize("language", ["en", "zh"])
def test_choice_near_ceiling_keeps_first_action_and_stops_at_current_sentence(language):
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", False)
    if language == "en":
        saved = "Mara unfolded the map. " + "Rain. " * 710 + "She found the missing"
        anchor, suffix = "She found the missing", " star."
        amount, action, stop = "718 words", "Mara unfolded the map.", "Finish the current sentence"
    else:
        saved = "林岚展开星图。" + "雨" * 705 + "她找到了星图"
        anchor, suffix = "她找到了星图", "的碎片。"
        amount, action, stop = "718字", "林岚展开星图。", "只收完当前句"
    chunks = []
    with provider((saved, "length"), (anchor + suffix, "stop")) as (gen, requests, _):
        result = StoryService(gen, language=language).generate_story_continuation(
            "A brass plate.", "Read the inscription.", {}, stream_callback=chunks.append
        )
    assert chunks == [result] == [saved + suffix]
    assert len(requests) == 2
    system, user = [m["content"] for m in requests[-1][0]["messages"]]
    assert action in user and action not in system
    assert user.endswith(anchor) and "then keep writing" not in user
    for part in system, user:
        assert "[MUST]" in part and amount in part and stop in part


@pytest.mark.parametrize("kind", [NarrativeKind.OPENING, NarrativeKind.CONTINUATION])
@pytest.mark.parametrize("changed", [False, True])
def test_scene_recovery_keeps_verified_longer_overlap_without_leaking_text_to_system(kind, changed):
    from src.ai.budgets import resolve_scene_budget
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", False)
    passage = "A narrow shaft of light from the attic window crossed the floor as the first rays of the morning came"
    echo = "of the morning came"
    tail = " through the cracked panes."
    first = "Mara opened the shutters. " + "Light. " * 500 + passage
    replay = passage.replace("attic", "kitchen") if changed else passage
    if kind == NarrativeKind.OPENING:
        first = first.replace("Light. " * 500, "Light. " * 350)
    replies = [(first, "length"), (replay + tail, "stop")]
    if changed:
        replies.append((echo + tail, "stop"))
    chunks = []
    with provider(*replies) as (gen, requests, _):
        if kind == NarrativeKind.OPENING:
            text = CharacterCreator(gen, language="en").generate_opening_story(
                {}, "Mara", "The sky", stream_callback=chunks.append
            )
        else:
            text = StoryService(gen, language="en").generate_story_continuation(
                "The sky.", "Look inside.", {}, stream_callback=chunks.append
            )
    assert "".join(chunks) == text == first + tail
    assert len(requests) == len(replies) <= resolve_scene_budget(kind, "expert", "en").prose_call_limit
    system, user = (m["content"] for m in requests[1][0]["messages"])
    assert "exact copy of the last line" in system and echo not in system
    assert user.endswith(echo) and user.count(echo) == 1
    assert "kitchen" not in str(requests[-1][0]["messages"])


@pytest.mark.parametrize("kind", [NarrativeKind.OPENING, NarrativeKind.CONTINUATION])
def test_no_echo_requested_at_whitespace_or_for_an_unrelated_json_field(kind):
    from src.ai.budgets import resolve_scene_budget

    for head, end in (("Mara opened the ", "door."), ('{"note":"Mara opened the ', 'door."}')):
        tracker = GenerationCallTracker(resolve_scene_budget(kind, "expert", "en"))
        tracker.consume("prose")
        with provider((head, "length"), (end, "stop")) as (gen, requests, _):
            text = gen.ai_client.call("Task", "Write", generation_tracker=tracker, language="en")
        assert text == head + end and tracker.prose_calls == 2
        assert "exact copy of the last line" not in requests[1][0]["messages"][0]["content"]


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("kind", [NarrativeKind.OPENING, NarrativeKind.CONTINUATION])
def test_scene_echo_only_stop_can_use_last_retry_without_showing_replayed_words(kind, language):
    from src.game.character_creation import CharacterCreator
    from src.game.story_service import StoryService

    set_feature("unified_narrative_budgets", False)
    if language == "en":
        first = "She raised the lamp"
        replay = "the last bolt began to slide"
        middle = " in the dark. " + "Light. " * 338 + replay
        anchor, echo, tail = "bolt began to slide", first, " free."
    else:
        first = "她缓缓举起提灯"
        replay = "她发现铜锁松动"
        middle = "。" + "灯火摇曳。" * 62 + replay
        anchor, echo, tail = replay[-6:], first[-6:], "了。"
    chunks = []
    with provider(
        (first, "length"), (echo + middle, "length"), (replay + "  ", "stop"), (anchor + tail, "stop")
    ) as (gen, requests, events):
        if kind == NarrativeKind.OPENING:
            result = CharacterCreator(gen, language=language).generate_opening_story(
                {}, "Mara", "The sky", stream_callback=chunks.append
            )
        else:
            result = StoryService(gen, language=language).generate_story_continuation(
                "The sky.", "Look inside.", {}, stream_callback=chunks.append
            )
    assert result == "".join(chunks) == first + middle + tail
    assert len(requests) == len(events) == 4
    assert [e["finish_reason"] for e in events] == ["length", "length", "stop", "stop"]
    (system, user) = (m["content"] for m in requests[-1][0]["messages"])
    assert ("only repeated" if language == "en" else "只重复") in system
    assert anchor not in system and user.endswith(anchor)
    assert requests[-1][0]["messages"][-1] == requests[-2][0]["messages"][-1]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_scene_echo_only_stop_never_publishes_a_partial_story_or_resets_the_budget(language):
    from src.ai.budgets import resolve_scene_budget

    tracker = GenerationCallTracker(resolve_scene_budget(NarrativeKind.OPENING, "expert", language))
    tracker.consume("prose")
    draft = "She raised the lamp" if language == "en" else "她缓缓举起提灯"
    echo = draft if language == "en" else draft[-6:]
    chunks = []
    with provider((draft, "length"), *[(echo, "stop")] * 3) as (gen, requests, _):
        with pytest.raises(AIResponseTruncatedError):
            gen.ai_client.call(
                "Story", "Open", generation_tracker=tracker, language=language, stream_callback=chunks.append
            )
    assert tracker.prose_calls == len(requests) == 4
    assert "".join(chunks) == draft


@pytest.mark.parametrize("mark", ["，", "。", "；", "：", "！", "？", "、", "…"])
def test_chinese_round_joins_replayed_paragraph_at_punctuation_before_the_next_cut(mark):
    tracker = GenerationCallTracker(
        resolve_narrative_budget(NarrativeKind.ROUND, GenerationOperation.GENERATE, "expert", "zh")
    )
    paragraph = (
        "屋里比外面更暗。她摸索着找到墙边的电闸箱，推上去，头顶一盏昏黄的灯闪了几下，亮了。"
        "靠墙一排木柜，柜门半敞" + mark
    )
    first = "她推开了门。\n\n" + paragraph
    middle = "她拉开其中一扇，里面塞满了发黄的登记簿"
    end = "，纸页边角卷起。"
    with provider(
        (first, "length"), (paragraph + middle, "length"), (middle[-6:] + end, "stop")
    ) as (gen, requests, _):
        result = gen.story_gen._call_required_round_story(
            language="zh", generation_tracker=tracker, system_prompt="写作", user_prompt="故事", max_tokens=240
        )
    assert result == first + middle + end
    assert len(requests) == tracker.prose_calls == 3
    assert requests[1][0]["messages"][-1]["content"].endswith(paragraph[-6:])
    saved = len((first + middle).replace("\n", ""))
    assert f"已写{saved}字" in requests[2][0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_punctuation_overlap_keeps_deliberate_repetition_in_the_visible_opening(opening_sse):
    intro = "她放下了手中的工具，轻声说：“再等一等，"
    new = "再等一等，马上就好了。”"
    with provider((intro, "length"), (intro[-6:] + new, "stop")) as (gen, requests, _):
        frames = await opening_sse(gen, "zh")
        cached = await opening_sse(gen, "zh")
    for stream in (frames, cached):
        assert stream[-1] == ("complete", {"full_story": intro + new})
        assert "".join(s for k, s in stream if k == "story") == intro + new
    assert len(requests) == 2


def test_punctuation_overlap_does_not_delete_an_unrelated_clause():
    from src.ai.budgets import resolve_scene_budget

    tracker = GenerationCallTracker(resolve_scene_budget(NarrativeKind.CONTINUATION, "expert", "zh"))
    tracker.consume("prose")
    first = "那扇门仍然开着，"
    new = "但木柜早已上锁。"
    with provider((first, "length"), (new, "stop")) as (gen, requests, _):
        result = gen.ai_client.call("写作", "故事", generation_tracker=tracker, language="zh")
    assert result == first + new
    assert tracker.prose_calls == len(requests) == 2


@pytest.mark.parametrize("marker", ["*", "**", "_", "__"])
def test_emphasis_after_punctuation_does_not_consume_a_story_retry(smoke_text, marker):
    opening, _, options, structured = smoke_text
    opening += f" {marker}Look up, and remember why you came.{marker}"
    continuation = f"{marker}She looked up.{marker} A light appeared."
    with provider(*[(s, "stop") for s in (opening, continuation, options, structured)]) as (gen, requests, events):
        details = _run_text_checks(gen)
    assert details["quality_retries"] == []
    assert len(requests) == len(events) == 4
    assert opening in requests[1][0]["messages"][-1]["content"]


@pytest.mark.parametrize(
    "fragment,issue",
    [
        ("*She turned.* Then *she waited*", "continuation_incomplete"),
        ("It stopped. She waited.*", "continuation_incomplete"),
        ("It stopped. **She waited.*", "continuation_incomplete"),
        ("It stopped. *She waited.* Then she left.", "continuation_sentences"),
        ("It stopped. *She waited!* *It moved?*", "continuation_sentences"),
        ("*She looked up.*", "continuation_sentences"),
        ("It stopped. She waited. **", "continuation_incomplete"),
    ],
)
def test_emphasis_does_not_conceal_sentence_count_or_missing_endings(fragment, issue):
    from scripts.model_smoke import _english_fixture_issue

    assert _english_fixture_issue(fragment, opening=False) == issue


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("saved", [371, 398, 400, 402])
def test_closing_a_nearly_full_opening_states_only_the_remaining_space(language, saved):
    from src.ai.budgets import resolve_scene_budget
    from src.ai.truncation_recovery import _prose_progress

    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", language)
    partial = ("风" if language == "zh" else "wind ") * saved
    prompt = _prose_progress(partial, budget)
    if saved < 400:
        remaining = 400 - saved
        assert (f"最多再写{remaining}字" if language == "zh" else f"at most {remaining} new words") in prompt
    else:
        assert ("已达上限" if language == "zh" else "at the limit") in prompt
    assert "-2" not in prompt


def test_short_topic_retry_includes_a_sentence_budget(smoke_text):
    wrong = smoke_text[0].replace("sealed observatory", "sealed iron gate")
    with provider(*[(s, "stop") for s in (wrong, *smoke_text)]) as (gen, requests, _):
        result = _run_text_checks(gen)
    retry = requests[1][0]["messages"][-1]["content"]
    assert result["quality_retries"] == ["opening_topic"]
    assert "five" in retry.lower() and "15 words" in retry
    assert "sealed observatory" in retry and wrong not in retry
    assert len(requests) == 5


def test_second_short_opening_still_fails_closed(smoke_text):
    opening = smoke_text[0]
    wrong = opening.replace("sealed observatory", "sealed iron gate")
    short = " ".join(opening.split()[:53]) + "."
    with provider((wrong, "stop"), (short, "stop")) as (gen, requests, _):
        with pytest.raises(ValueError, match="opening_length"):
            _run_text_checks(gen)
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("language,pieces,expected", [
    ("en", ["Click End", " Turn. ", "Mara waited."], "Mara waited."),
    ("zh", ["她抬头。点", "击继", "续。月亮出来了。"], "她抬头。月亮出来了。"),
])
async def test_opening_joins_control_before_publishing_or_caching(opening_sse, language, pieces, expected):
    with provider(_opening_response(*pieces)) as (gen, requests, _):
        first = await opening_sse(gen, language)
        replay = await opening_sse(gen, language)
    assert replay[0] == ("status", {"phase": "cached"})
    assert len(requests) == 1
    for frames in (first, replay):
        assert frames[-1] == ("complete", {"full_story": expected})
        assert "".join(text for kind, text in frames if kind == "story") == expected
