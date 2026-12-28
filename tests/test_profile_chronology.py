"""A cast profile describes the opening position, not a history of play."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from config.prompts.story_prompts import build_daily_story_mode_constraint, get_round_event_prompt
from src.ai.daily_opening import split_daily_opening_issues, validate_daily_first_opening
from src.game.character_creation import CharacterCreator
from src.game.daily_timeline import build_daily_timeline

pytestmark = pytest.mark.unit


def test_generated_cast_preserves_present_roles_without_scripting_future_days():
    provider = Mock()
    provider.generate_completion_json.side_effect = [
        {
            "name": "陆佳宁",
            "role": "表姐",
            "relationship_desc": (
                "陆佳宁是陈澄母亲周芸的妹妹周慧的女儿，催他当面跟姑妈说清楚。"
                "第四天便民窗口撞见陈澄，只答应替他挡半个月。"
            ),
        },
        {
            "relationships_description": (
                "回镇头几天，陈澄陆续撞上三张绕不开的脸：沈知夏替他找了铺面；"
                "第三天遇上顾长庚；第四天陆佳宁答应替他挡半个月。"
            )
        },
    ]
    creator = CharacterCreator(provider)
    cousin = creator.generate_single_relationship_person("陈澄", "开店", {}, [], 0, 3)
    assert cousin["relationship"] == cousin["relationship_desc"]
    assert "周慧的女儿" in cousin["relationship"] and "姨妈" in cousin["relationship"]
    assert "姑妈" not in cousin["relationship"] and "第四天" not in cousin["relationship"]
    people = [
        {"name": "沈知夏", "role": "青梅竹马"},
        {"name": "顾长庚", "role": "父亲旧友"},
        cousin,
    ]
    summary = creator.generate_relationships_summary("陈澄", "开店", {}, people)
    assert all(person["name"] in summary and person["role"] in summary for person in people)
    assert all(phrase not in summary for phrase in ("第三天", "替他挡", "替他找了铺面"))


def test_generated_world_is_brief_and_precise_claims_remain_marked():
    label = "故事设定假设，不代表现实法规或统计："
    provider = Mock()
    provider.generate_completion.return_value = json.dumps(
        {
            "world_description": "老街房租上涨。" * 50,
            "social_system": label
            + "备案需要三天。"
            + label
            + "另有审批。以上内容不构成现实法律、合规或经济建议。",
            "economy": "空置率为20%。",
        }
    )
    world = CharacterCreator(provider).generate_setting("world", "陈澄", "开店", {})
    assert world["world_description"] == "老街房租上涨。"
    assert world["social_system"] == label + "备案需要三天。另有审批。"
    assert world["economy"] == label + "空置率为20%。"


def test_existing_roster_does_not_leak_predictions_into_daily_prompt_or_mutate_save():
    state = {"timeline": build_daily_timeline(start_date="2026-08-13", day_index=1)}
    people = [
        {"name": "顾长庚", "role": "旧友", "relationship": "曾与父亲共事。第三天递来镊子。"},
        {"name": "沈知夏", "role": "同学", "relationship_desc": "三年前入学第三天两人相识。"},
    ]
    settings = {"relationships": {"key_people": people}}
    before = deepcopy(settings)
    prompt = get_round_event_prompt(state, "zh", 0, "", settings)
    assert "曾与父亲共事" in prompt and "三年前入学第三天两人相识" in prompt
    assert "第三天递来镊子" not in prompt
    assert settings == before


def _second_day(previous):
    return {
        "timeline": build_daily_timeline(start_date="2026-08-13", day_index=1),
        "day_history": [
            {"day_index": 0, "event_description": previous, "choice": "询问可信任的人"}
        ],
    }


def test_rejected_unplayed_conversation_does_not_turn_a_choice_into_yesterday_dialogue():
    previous = "陈澄始终记着自己的心愿——“开一间修表铺”，但局势仍有未知。清晨，他停下脚步。"
    state = _second_day(previous)
    prompt = build_daily_story_mode_constraint(state, {}, "zh")
    assert previous in prompt and "询问可信任的人" in prompt and "昨日对话" in prompt
    story = "沈知夏擦了擦杯子，问道：“稀客啊，昨天说找铺面，今天就来报喜了？”"
    hard, _ = split_daily_opening_issues(validate_daily_first_opening(story, state, {}, "zh"))
    assert any("昨日对话" in issue for issue in hard)
    for preserved in (
        "沈知夏擦了擦杯子，问道：“你昨天没说，今天要找铺面吗？”",
        "沈知夏擦了擦杯子，问道：“如果你昨天说了，我会不帮你吗？”",
        "想到昨天的决定，陈澄问沈知夏：“能帮我找间铺面吗？”",
    ):
        assert validate_daily_first_opening(preserved, state, {}, "zh") == []
    assert (
        validate_daily_first_opening(story, _second_day("陈澄说：“我要找间铺面。”"), {}, "zh") == []
    )
    state["day_history"] = []
    assert validate_daily_first_opening(story, state, {}, "zh") == []


def test_only_explicit_unsupported_dialogue_is_blocked_after_a_short_opening():
    from src.ai.daily_opening import build_first_day_fallback_candidate

    previous = build_first_day_fallback_candidate(
        {"player_name": "李青", "life_vision": "我想开一家书店"}, {}, "zh"
    )
    assert "今天能交定金吗" in previous
    state = _second_day(previous)
    state["day_history"][0]["delivery_code"] = "SAFE_FIRST_DAY_FALLBACK"
    for supported in (
        "李青转身对房东说：“你昨天说的定金，能不能先付一半？”",
        "李青试探着问房东：“昨天说的定金能少交一半吗？”",
        "房东招了招手：“我昨天说的定金，今天能交吗？”",
    ):
        assert not validate_daily_first_opening(supported, state, {}, "zh")

    state["day_history"][0]["event_description"] = "清晨，李青停下脚步，把已经知道的事实重新理清。"
    assert "开场停在来人提问" not in build_daily_story_mode_constraint(state, {}, "zh")
    assert not validate_daily_first_opening("他昨天说走就走，今天又回来了。", state, {}, "zh")


def test_english_recollection_does_not_use_stale_or_missing_history():
    state = _second_day("A solitary evening passed at the window.")
    claim = 'The neighbor stopped under a tree. "You promised yesterday to come to the party."'
    assert validate_daily_first_opening(claim, state, {}, "en")
    state["day_history"][0]["day_index"] = 5
    assert not validate_daily_first_opening(claim, state, {}, "en")


def test_no_kinship_inference_from_cousin_title_alone_or_unrelated_aunt():
    from src.game.opening_profile import opening_profile_text

    relationship = "表姐陪她拜访了姑妈。"
    assert opening_profile_text(relationship) == relationship
    named = "程琳是她母亲苏芸的姐姐苏雪的女儿，称苏芸为姑妈。姑妈程梅是另一位亲人。"
    assert opening_profile_text(named) == named.replace("称苏芸为姑妈", "称苏芸为姨妈")


def test_long_world_keeps_whole_sentences_and_does_not_cut_decimals():
    from src.game.world_fact_safety import concise_generated_world

    body = "The vacancy rate is 6.2%. " + " ".join(
        f"Unit {n} is currently available." for n in range(50)
    )
    result = concise_generated_world({"economy": body}, language="en")["economy"]
    assert result.startswith("Fictional story assumption")
    assert "6.2%" in result and result.endswith("available.")
    assert len(result) < 340


@pytest.mark.parametrize(
    "text",
    [
        "沈知夏是陈澄报到第一天就认识的同学。两家是邻居。",
        "开学第一天两人就成了朋友。一直互相照顾。",
        "She was his best friend from the first day they met. He owes her money.",
        "入职第三天就认识的同事，彼此信任。",
    ],
)
def test_already_established_friendships_survive_ordinal_dates(text):
    from src.game.opening_profile import opening_profile_text

    assert opening_profile_text(text) == text


def test_only_predicted_scenes_are_removed_from_mixed_profile():
    from src.game.opening_profile import opening_profile_text

    text = "两家是邻居。第三天表姐会递来钥匙。母亲独自抚养他长大。第四天他会签约。"
    assert opening_profile_text(text) == "两家是邻居。母亲独自抚养他长大。"
