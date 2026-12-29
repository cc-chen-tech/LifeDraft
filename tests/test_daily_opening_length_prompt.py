"""First-day length guidance at the real SDK boundary with a loopback provider."""

import json

import pytest

from config.feature_flags import FEATURE_DEFAULTS, set_feature
from config.prompts.story_prompts import get_round_event_prompt
from src.ai.budgets import length_correction, resolve_narrative_budget
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit

_FLAG = "compact_daily_opening_prompt"
_STORY = (
    "林岚想保住书店，却没钱续租。\n\n"
    "早上她在柜台翻开账本，逐笔核对租金。门外传来敲门声，房东已经到了。"
    "她看着还没填好的支票，迟迟没有落笔。"
)
_REVIEW = json.dumps({"issues": [], "should_retry": False})
_OPTIONS = json.dumps({"options": [
    {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
    for i, text in enumerate(("商谈延期交租", "再核对账本", "让房东先进门"))
]}, ensure_ascii=False)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
def test_master_first_day_prompt_and_actual_length_limit(enabled, overflow):
    budget = resolve_narrative_budget("round", "generate", "master", "zh")
    low, high = budget.length.target_min, budget.length.target_max
    overlong = _STORY + "她把旧账上的数字一笔笔抄到了纸上。" * 130
    correction = length_correction(overlong, budget)
    assert correction
    responses = ([overlong] if overflow else []) + [_STORY, _REVIEW, _OPTIONS]
    with round_settings(), round_transport(*responses, day=0, quality="master") as session:
        generate, args, tracker, requests, chunks = session
        set_feature(_FLAG, enabled)
        event = generate(**args)
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1 + overflow, 1, 1)
    assert len(requests) == len(responses)
    assert event.event_description == _STORY
    assert "".join(chunks) == _STORY
    assert tracker.budget == budget
    assert requests[0]["max_tokens"] == budget.max_output_tokens
    prompt = requests[0]["messages"][-1]["content"]
    if enabled:
        assert f"按约{low}字的短篇构思" in prompt
        assert prompt.count(f"{high}字") == 1
        assert f"绝不超过{high}字" in prompt
        assert f"{low}-{high}字" not in prompt
    else:
        assert f"{low}-{high}字" in prompt
    if overflow:
        assert correction in requests[1]["messages"][-1]["content"]


def test_no_player_prompt_changes_by_default():
    assert FEATURE_DEFAULTS[_FLAG] is False


@pytest.mark.parametrize(("language", "level", "day"), [
    ("zh", "master", 1), ("zh", "master", None),
    ("zh", "fast", 0), ("zh", "expert", 0), ("en", "master", 0),
])
def test_other_prompts_remain_identical(language, level, day):
    state = {"player_name": "林岚" if language == "zh" else "Mara", "week": 0, "age": 28}
    if day is not None:
        state["timeline"] = build_daily_timeline(start_date="2026-08-12", day_index=day)
    with round_settings():
        def render(enabled):
            set_feature(_FLAG, enabled)
            return get_round_event_prompt(state, language, 0, "", {}, quality_level=level)

        assert render(False) == render(True)
