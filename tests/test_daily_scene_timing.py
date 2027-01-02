"""Prose chronology must survive stale projections without relaxing hard constraints."""
from types import SimpleNamespace

import pytest

from config.feature_flags import set_feature
from config.prompts.story_prompts import build_daily_story_mode_constraint, get_round_event_prompt
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("projection", [True, False])
@pytest.mark.parametrize("payoff", [True, False])
@pytest.mark.parametrize("canonical", ["", "新的正文和已接受的选择"])
def test_large_unconfirmed_world_cache_cannot_outweigh_recent_accepted_prose(projection, payoff, canonical):
    from src.game.world_constraint_freshness import author_context

    with round_settings():
        set_feature("daily_choice_payoff", payoff)
        set_feature("daily_world_projection_v1", projection)
        hints = "只约好下月碰面。" * 720
        expected = bool(projection and payoff and canonical)
        world = SimpleNamespace(canonical_tail=canonical, soft_context=hints)
        text = author_context(world)
        assert (hints not in text) is expected
        assert canonical in text
        assert world.soft_context == hints
        world.soft_context = "少量未核实的写作线索"
        assert world.soft_context in author_context(world)


@pytest.mark.parametrize("length", ["listen", "standard"])
def test_a_promise_stays_on_the_day_it_was_made_and_the_choice_stays_in_the_future(length):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        set_feature("daily_listening_length", True)
        set_feature("daily_world_projection_v1", True)
        first = "船东叮嘱她：“三日后再来收船。”"
        yesterday = "船东把名单收起来：“改了，明日午时前把船契交给你。”"
        action = "午后亲自到船厂接母亲"
        player = dict(
            player_name="林岚", age=25, daily_chapter_length=length,
            timeline=build_daily_timeline(start_date="2026-09-10", day_index=24),
            day_history=[
                dict(day_index=21, event_description=first, choice="查看船期"),
                dict(day_index=23, event_description=yesterday, choice=action),
            ],
        )
        pages = f"第22天已接受故事：{first}\n第24天已接受故事：{yesterday}"
        closing = build_daily_story_mode_constraint(player, {}, "zh", history_context=pages)
        prompt = get_round_event_prompt(player, "zh", 0, pages, {}, daily_instructions=closing)
        assert prompt.count(yesterday) == 1 and prompt.index(first) < prompt.index(yesterday)
        assert "第24天" in closing and "第25天" in closing and action in closing
        assert "明日" in closing and "回忆" in closing and "传闻" in closing
        assert "同时" in closing and "先后" in closing
        assert "本周前几轮" not in prompt
        if length == "listen":
            assert prompt.index("【写作要求】") < prompt.index(pages)
            assert "每部分约" not in prompt and "全文最多3200字" in prompt
            assert "付出" in closing and "行动" in closing and "余波" in closing
        player["day_history"][-1]["status"] = "retracted"
        closing = build_daily_story_mode_constraint(player, {}, "zh")
        assert action not in closing and yesterday not in closing and "第24天的明日" not in closing
