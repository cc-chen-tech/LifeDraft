"""Reproduce provider token limits at the SDK boundary, including nested cuts."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from dataclasses import replace

import httpx
import openai
import pytest

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import ModelEventCollector, _run_text_checks
from src.ai.budgets import (
    GenerationBudgetExceeded,
    GenerationCallTracker,
    GenerationOperation,
    NarrativeKind,
    resolve_narrative_budget,
)
from src.ai.client import AIResponseTruncatedError
from src.ai.generator import EventGenerator
from src.observability.model_telemetry import classify_model_error
from src.services.base_extraction import BaseExtractionService

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def features():
    reset_features()
    set_feature("truncation_recovery", True)
    yield
    reset_features()


@contextmanager
def provider(*parts):
    """Keep the real SDK, application client, telemetry and text/stream parsers."""
    requests = []
    collector = ModelEventCollector()
    logger = logging.getLogger("model")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(collector)

    def handle(request):
        body = json.loads(request.content)
        requests.append((body, request.extensions["timeout"]["read"]))
        assert len(requests) <= len(parts), "unexpected extra provider call"
        text, reason = parts[len(requests) - 1]
        chunk = {"id": "test", "model": body["model"], "created": 1}
        chunk["usage"] = {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}
        choice = {"index": 0, "finish_reason": reason}
        if body.get("stream"):
            choice["delta"] = {"content": text}
            chunk.update(object="chat.completion.chunk", choices=[choice])
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        choice["message"] = {"role": "assistant", "content": text}
        chunk.update(object="chat.completion", choices=[choice])
        return httpx.Response(200, json=chunk)

    try:
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            generator = EventGenerator(
                api_key="test-only", model="deepseek-v4-flash", use_cache=False
            )
            generator.ai_client.client = openai.OpenAI(
                api_key="test-only",
                base_url="https://test.invalid/v1",
                http_client=http,
                max_retries=0,
            )
            yield generator, requests, collector.events
    finally:
        logger.removeHandler(collector)
        logger.setLevel(level)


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


@pytest.mark.parametrize("double_cut", [False, True])
def test_release_smoke_bounds_english_text_and_continues_the_actual_opening(double_cut):
    opening = (
        "On the last morning of winter, a traveler reached a sealed observatory. "
        "She brushed snow from the brass lock and held her lantern close. "
        "Inside the keyhole a star was turning, its light just bright enough "
        "to reveal a tiny inscription in her own handwriting. She knew that "
        "the words would fade the instant she read them aloud."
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
        ('{"ok":true,"items":["ready"]}', "stop"),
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
    assert "Private unfinished" not in str(failure.value)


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
    "prefix,suffix,expected",
    [
        ("I lit the", "lantern and ran.", "I lit the lantern and ran."),
        (
            "On the fourth morning I left",
            "the observatory.",
            "On the fourth morning I left the observatory.",
        ),
        (
            "The slat swung wide,",
            "and cold air poured out.",
            "The slat swung wide, and cold air poured out.",
        ),
        (
            "The first log ended.",
            "She turned the page.",
            "The first log ended. She turned the page.",
        ),
        ("We reached the observ", "atory.", "We reached the observatory."),
        ("Then a travele", "r arrived.", "Then a traveler arrived."),
    ],
)
def test_english_suffix_without_overlap_uses_existing_word_boundaries(prefix, suffix, expected):
    with provider((prefix, "length"), (suffix, "stop")) as (gen, requests, events):
        story = gen.generate_completion(
            "Write about a traveler who left the lantern at the observatory.", language="en"
        )
    assert story == expected
    assert len(requests) == len(events) == 2


@pytest.mark.parametrize(
    "prompt,prefix,bare,confirmed,expected",
    [
        (
            "Write about a traveler at the observatory.",
            "On the fourth morning I left",
            "the observatory.",
            "fourth morning I left the observatory.",
            "On the fourth morning I left the observatory.",
        ),
        (
            "Write about a traveler at the observatory.",
            "I lit the",
            "lantern and ran.",
            "I lit the lantern and ran.",
            "I lit the lantern and ran.",
        ),
        (
            "She was nowhere. He is now here.",
            "They are now",
            "here.",
            "They are now here.",
            "They are now here.",
        ),
        (
            "Write a story set in a castle.",
            "The light was dim. I went in",
            "side.",
            "dim. I went inside.",
            "The light was dim. I went inside.",
        ),
        (
            "Show her in the mirror.",
            "She saw her",
            "self.",
            "She saw herself.",
            "She saw herself.",
        ),
        (
            "Write about the side of a hill.",
            "The visitors went in",
            "side.",
            "The visitors went inside.",
            "The visitors went inside.",
        ),
    ],
)
def test_ambiguous_spelling_requires_evidence_for_the_whole_join(
    prompt, prefix, bare, confirmed, expected
):
    with provider((prefix, "length"), (bare, "stop"), (confirmed, "stop")) as (gen, requests, _):
        story = gen.generate_completion(prompt, language="en")
    assert story == expected
    assert len(requests) == 3
