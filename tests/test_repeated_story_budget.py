"""A duplicate stays a hard rejection across inner and outer daily retries."""

from unittest.mock import Mock

import pytest

from src.ai.story_exceptions import (
    GenerationFailureCode,
    StoryGenerationFailure,
    build_generation_failure,
)
from src.ai.story_generator import StoryGenerator
from src.ai.story_validation import FindingSeverity

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("constraint_harness_disabled")]

_COMMITTED = "林岚推开门，桌上放着一整页未结的旧账。她收好纸笔，留下字条，起身准备去街市。" * 8
_DISTINCT = "林岚在渡口看见一条客船，船夫正在招呼行人登船。她数了数钱袋里的铜钱，犹豫是否过河。" * 8


@pytest.fixture
def daily_request(monkeypatch):
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    options = Mock()
    options.validate_options_consistency.return_value = []
    return {
        "player_state": {
            "player_name": "林岚",
            "timeline": {"version": 2, "day_index": 2, "day_number": 3},
        },
        "language": "zh",
        "round_number": 2,
        "round_context": "",
        "last_round_full_story": _COMMITTED,
        "option_generator": options,
        "status_callback": Mock(),
        "stream_callback": Mock(),
    }


@pytest.mark.parametrize("quality,limit", [("fast", 2), ("expert", 5)])
def test_last_duplicate_keeps_its_cause_without_an_extra_retry(daily_request, quality, limit):
    client = Mock(model="test")
    client.call.return_value = _COMMITTED
    with pytest.raises(StoryGenerationFailure) as exc:
        StoryGenerator(client, quality).generate_round_event(**daily_request)

    failure = build_generation_failure(exc.value, quality_level=quality, operation_id="test")
    assert failure.code is GenerationFailureCode.REPEATED_CONTENT
    assert failure.attempts_used == client.call.call_count == limit
    assert any(
        finding.code == "REPEATED_CONTENT" and finding.severity is FindingSeverity.HARD
        for finding in exc.value.findings
    )
    assert "allowance exhausted" not in str(exc.value)
    assert daily_request["status_callback"].call_args.args[0] != "retry"
    daily_request["option_generator"].generate_options_only.assert_not_called()
    daily_request["stream_callback"].assert_not_called()


def test_fresh_candidates_keep_one_rewrite_hint_and_only_new_text_is_delivered(daily_request):
    client = Mock(model="test")
    client.call.side_effect = [_COMMITTED] * 4 + [_DISTINCT]
    StoryGenerator(client, "expert").generate_round_event(**daily_request)

    prompts = [call.kwargs["user_prompt"] for call in client.call.call_args_list]
    assert [prompt.count("【重复正文修正") for prompt in prompts] == [0, 1, 1, 1, 1]
    options = daily_request["option_generator"].generate_options_only
    options.assert_called_once()
    assert options.call_args.kwargs["story_description"] == _DISTINCT
    daily_request["stream_callback"].assert_called_once_with(_DISTINCT)


def test_model_fallback_calls_also_count_before_requesting_a_rewrite(daily_request):
    def last_prose_call(**kwargs):
        kwargs["generation_tracker"].consume_retry()
        return _COMMITTED

    client = Mock(model="test")
    client.call.side_effect = last_prose_call
    with pytest.raises(StoryGenerationFailure) as exc:
        StoryGenerator(client, "fast").generate_round_event(**daily_request)

    failure = build_generation_failure(exc.value, quality_level="fast", operation_id="test")
    assert failure.code is GenerationFailureCode.REPEATED_CONTENT
    assert failure.attempts_used == 2
    client.call.assert_called_once()
    daily_request["status_callback"].assert_called_once()
    daily_request["stream_callback"].assert_not_called()


def test_nonduplicate_rewrite_still_needs_to_pass_quick_validation(daily_request):
    client = Mock(model="test")
    client.call.side_effect = [_COMMITTED, "我推开门，我在码头等候最后一班渡船。" * 15]
    with pytest.raises(StoryGenerationFailure) as exc:
        StoryGenerator(client, "fast").generate_round_event(**daily_request)

    failure = build_generation_failure(exc.value, quality_level="fast", operation_id="test")
    assert "第一人称" in failure.detail
    assert failure.code is not GenerationFailureCode.REPEATED_CONTENT
    daily_request["option_generator"].generate_options_only.assert_not_called()
    daily_request["stream_callback"].assert_not_called()


def test_first_day_fallback_cannot_redeliver_the_duplicate_it_replaces(daily_request):
    from src.ai.daily_opening import build_first_day_fallback
    from src.ai.text_quality import normalize_generated_story

    state = {
        "player_name": "Luna", "life_vision": "Open a community bookshop",
        "timeline": {"version": 2, "day_index": 0, "day_number": 1},
    }
    opening, _ = build_first_day_fallback(state, {}, "en")
    previous = normalize_generated_story(opening, language="en")
    daily_request.update(player_state=state, language="en", last_round_full_story=previous)
    client = Mock(model="test")
    client.call.return_value = previous
    with pytest.raises(StoryGenerationFailure) as exc:
        StoryGenerator(client, "fast").generate_round_event(**daily_request)
    failure = build_generation_failure(exc.value, quality_level="fast", operation_id="test")
    assert failure.code is GenerationFailureCode.REPEATED_CONTENT
    daily_request["stream_callback"].assert_not_called()
