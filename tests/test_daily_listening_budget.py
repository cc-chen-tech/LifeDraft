"""The time a daily chapter is meant to occupy is independent of the quality tier."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from config.feature_flags import FEATURE_DEFAULTS, set_feature
from config.prompts.story_prompts import get_round_event_prompt
from src.ai import budgets
from src.ai.prose_length import draft_correction
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings

pytestmark = pytest.mark.unit
_FLAG = "daily_listening_length"


def _state(day=3):
    return {
        "timeline": build_daily_timeline(start_date="2026-01-01", day_index=day),
        "day_history": [{"day_index": i, "choice": "请师父当面听完来龙去脉"} for i in range(day)],
        "daily_chapter_length": "listen", "player_name": "林岚",
    }


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
@pytest.mark.parametrize("day", [0, 3])
def test_long_reading_keeps_the_tier_and_one_shared_output_budget(day, quality):
    state = _state(day)
    before = deepcopy(state)
    with round_settings():
        set_feature(_FLAG, True)
        set_feature("compact_daily_opening_prompt", True)
        regular = budgets.resolve_narrative_budget("round", "generate", quality, "zh")
        prompt = get_round_event_prompt(state, "zh", 0, "", {}, quality_level=quality)
        assert "3200" in prompt and "2800" in prompt and "短篇构思" not in prompt
        assert "段落间留空行" in prompt and "自然段，每段约" not in prompt
        assert "一段生动的故事" not in prompt and "完整一章" in prompt
        assert "不输出提纲" in prompt
        assert "聚焦一个场景" not in prompt and "抉择出现就完整收束" not in prompt
        assert f"{regular.length.target_min}-{regular.length.target_max}字" not in prompt
        budget = budgets.resolve_daily_round_budget(state, quality, "zh")
        assert budget == budgets.resolve_daily_round_budget(SimpleNamespace(**state), quality, "zh")
        assert (budget.length.target_min, budget.length.target_max) == (2800, 3200)
        assert budget.quality_level == quality and budget.max_output_tokens == 6144
        assert budget.total_call_limit == regular.total_call_limit
        assert budget.total_deadline_seconds == regular.total_deadline_seconds
        assert budgets.length_correction("门" * 3199 + "。\n\n", budget) == ""
        assert budgets.length_correction("窗" * 1940 + "。", budget) == ""
        fix = draft_correction("门" * 3200 + "。", budget)
        assert "3201" in fix and "四个自然段" not in fix and "3200" in fix
        assert state == before


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
@pytest.mark.parametrize("change", ["off", "en", "weekly", "unknown", "standard", "missing"])
def test_no_budget_or_prompt_drift_outside_an_explicit_daily_selection(change, quality):
    assert FEATURE_DEFAULTS[_FLAG] is False
    language = "en" if change == "en" else "zh"
    with round_settings():
        state = _state()
        if change == "weekly":
            del state["timeline"]
        if change == "missing":
            del state["daily_chapter_length"]
        if change in ("unknown", "standard"):
            state["daily_chapter_length"] = change
        set_feature(_FLAG, False)
        baseline = get_round_event_prompt(state, language, 0, "", {}, quality_level=quality)
        set_feature(_FLAG, change != "off")
        assert get_round_event_prompt(state, language, 0, "", {}, quality_level=quality) == baseline
        assert budgets.resolve_daily_round_budget(state, quality, language) == budgets.resolve_narrative_budget(
            "round", "generate", quality, language
        )


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_scheduled_and_normal_chapters_reach_the_provider_with_the_same_limits(quality):
    from src.game.round.event_generator import RoundEventGenerator
    from tests.story_round_transport import round_transport
    from tests.test_daily_choice_payoff import _OPTIONS
    from src.ai.e2e_story_provider import _daily_story_zh

    with round_settings():
        set_feature(_FLAG, True)
        state = _state()
        expected = budgets.resolve_daily_round_budget(state, quality, "zh")
        source = _daily_story_zh(expected)
        args = [source, _OPTIONS]
        if quality != "fast":
            args.insert(1, '{"issues":[],"should_retry":false}')
        with round_transport(*args, quality=quality, day=3) as session:
            generate, call, _, requests, chunks = session
            set_feature(_FLAG, True)
            call["player_state"].update(state)
            call.pop("generation_tracker")
            event = generate(**call)
            assert requests[0]["max_tokens"] == expected.max_output_tokens
            assert "3200" in requests[0]["messages"][-1]["content"]
            system = next(m["content"] for m in requests[0]["messages"] if m["role"] == "system")
            assert "完整一章" in system and "写一段" not in system
            assert "专业风险表达红线" in system
            assert event.event_description == source == "".join(chunks)
            assert event.delivery_notice is None and len(event.options) == 3
            assert len(requests) == len(args)
        owner = SimpleNamespace(ai_generator=SimpleNamespace(quality_level=quality), language="zh")
        prompt = RoundEventGenerator._build_scheduled_event_prompt(
            owner, [{"description": "到铺子里交接", "parties": ["林岚"]}], state, {}, "zh"
        )
        assert "2800-3200" in prompt
        tracker = RoundEventGenerator._round_tracker(owner, daily=True, state=state)
        assert tracker.budget.max_output_tokens == 6144 and tracker.budget.length == expected.length


def test_local_edit_cannot_shrink_a_long_chapter_to_the_old_quality_limit():
    from src.ai.story_rewriter import RevisionTracker
    from src.ai.e2e_story_provider import _daily_story_zh

    with round_settings():
        set_feature(_FLAG, True)
        state = _state()
        source = _daily_story_zh(budgets.resolve_daily_round_budget(state, "expert", "zh"))
        tracker = RevisionTracker.for_edit(
            SimpleNamespace(quality_level="expert"), "zh", daily=True, original_story=source, state=state
        )
        assert tracker.budget.length.target_max == 3200
        assert tracker.budget.max_output_tokens == 6144
        assert not budgets.length_correction(source, tracker.budget)
        regen = RevisionTracker(
            "expert", "zh", daily=True, operation=budgets.GenerationOperation.REGENERATE, state=state
        )
        assert regen.budget.length.target_min == 2800
        assert regen.budget.length.target_max == 3200
