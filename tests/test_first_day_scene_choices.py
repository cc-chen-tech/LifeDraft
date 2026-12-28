"""Rejected prose must not turn a playable first day into a form summary."""

from unittest.mock import MagicMock

import pytest

from src.ai.daily_opening import validate_daily_first_opening
from src.ai.harness.quality_level import QualityLevel
from src.ai.story_generator import StoryGenerator

pytestmark = [pytest.mark.unit]


def _rejected_first_day(monkeypatch, vision, name, settings):
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    client = MagicMock()
    client.call.return_value = "# 第一章\n\n清晨，一切都没有发生。"
    options = MagicMock()
    state = {
        "game_id": 888,
        "player_name": name,
        "life_vision": vision,
        "timeline": {"version": 2, "day_index": 0, "day_number": 1},
    }
    event = StoryGenerator(client, quality_level=QualityLevel.EXPERT).generate_round_event(
        player_state=state,
        character_settings={"name": name, **settings},
        language="zh",
        round_number=0,
        round_context="",
        option_generator=options,
    )
    assert event.delivery_notice.code == "SAFE_FIRST_DAY_FALLBACK"
    assert validate_daily_first_opening(event.event_description, state, settings, "zh") == []
    assert len({option.text for option in event.options}) == 3
    assert sum(option.likely_choice for option in event.options) == 1
    assert all(len(option.text) <= 40 and option.transition_text for option in event.options)
    options.generate_options_only.assert_not_called()
    return event


@pytest.mark.parametrize(
    ("name", "shop", "role", "contact", "secret"),
    [
        ("陈澄", "小修表铺", "母亲", "周芸", "辞职"),
        ("江蓝", "社区书店", "姐姐", "江晓", "休学"),
    ],
)
def test_fallback_uses_goal_and_disclosure_stakes_without_reciting_the_bio(
    monkeypatch, name, shop, role, contact, secret
):
    vision = (
        f"2026年，28岁的{name}刚回到江南小镇。"
        f"想在三十天内开一家独立的{shop}，瞒着{role}{contact}自己已{secret}这件事。"
    )
    event = _rejected_first_day(
        monkeypatch,
        vision,
        name,
        {"family": {"family_members": [{"name": contact, "relationship": role}]}},
    )
    story = event.event_description
    assert "28岁" not in story and "2026年" not in story
    assert all(token in story for token in ("三十天", shop, role, contact, secret, "定金"))
    recommended = next(option.text for option in event.options if option.likely_choice)
    assert shop in recommended
    assert any(role in option.text and secret in option.text for option in event.options)
    assert any("定金" in option.text for option in event.options)


def test_non_shop_dilemma_uses_the_goal_without_importing_an_unscheduled_encounter(monkeypatch):
    event = _rejected_first_day(
        monkeypatch,
        "2026年，林岚刚刚离开家乡。她想完成第一部长篇小说。",
        "林岚",
        {"relationships": {"key_people": [{"name": "叶青", "role": "第三天才认识的编辑"}]}},
    )
    assert "2026年" not in event.event_description
    assert "叶青" not in event.event_description
    assert "长篇小说" in event.event_description
    assert any("长篇小说" in option.text for option in event.options)
    assert all("铺" not in option.text for option in event.options)


def test_dialogue_scenario_drops_writing_instructions(monkeypatch):
    event = _rejected_first_day(
        monkeypatch,
        "近未来都市，调查记者，追查科技公司的黑幕，第三人称叙事。",
        "靳云",
        {},
    )
    assert "第三人称" not in event.event_description
    assert "科技公司的黑幕" in event.event_description
    assert any("姓名" in opt.text for opt in event.options)
    assert any("消息" in opt.text for opt in event.options)


def test_negation_does_not_create_a_shop_visit(monkeypatch):
    event = _rejected_first_day(monkeypatch, "不想开一家书店，想完成第一部小说。", "林岚", {})
    assert "小说" in event.event_description
    assert "定金" not in event.event_description


@pytest.mark.parametrize(
    "vision",
    [
        "我想关闭已经开了十年的书店。",
        "我想开一家网店。",
        "我想离开一家书店。",
        "我想接手家人开的一家餐馆。",
        "我想开一家线上书店。",
        "我想在淘宝开一家书店。",
        "我想开一家虚拟咖啡馆。",
        "我想开一家书店，不打算另租铺面。",
        "我不再打算开一家书店。",
    ],
)
def test_only_new_physical_shops_should_require_a_lease(monkeypatch, vision):
    event = _rejected_first_day(monkeypatch, vision, "林岚", {})
    if "不再打算" in vision:
        assert "不再打算" in event.event_description
    text = event.event_description + "".join(opt.text for opt in event.options)
    assert all(token not in text for token in ("房东", "定金", "租金", "留住铺面"))
