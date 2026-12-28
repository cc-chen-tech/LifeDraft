"""Exercise the real settlement → save → evidence → answer boundary."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from src.ai.models import EventOption, GameEvent
from src.game.assistant_grounding import (
    MAX_EVIDENCE_RECORDS,
    AssistantEvidence,
    AssistantGroundingService,
)
from src.game.daily_timeline import build_daily_timeline
from src.game.round.daily_choice_processor import DailyChoiceProcessor
from src.game.state import PlayerState

pytestmark = [pytest.mark.unit]


def _settled(choice: str = "请苏敏留下核对纸样") -> PlayerState:
    player = PlayerState(
        player_name="林岚",
        energy=50,
        mood=50,
        knowledge=50,
        age=31,
        timeline=build_daily_timeline(start_date="0690-08-13", day_index=0),
        timeline_version=2,
    )
    event = GameEvent(
        event_id="daily-first",
        revision=2,
        story_date="0690-08-13",
        event_description=(
            "城里下了三天雨。" * 40
            + "纸坊掌柜验过纸，说这张黄麻纸帘纹是旧式的。苏敏说要去找师傅，还没动身。"
        ),
        options=[
            EventOption(
                text="叫上掌柜一起追出去",
                likely_choice=True,
                effects={"relationships": {"苏敏": 9}},
            ),
            EventOption(text=choice, effects={"relationships": {"苏敏": -3}}),
        ],
    )
    DailyChoiceProcessor(
        player_state_getter=lambda: player,
        current_event_getter=lambda: event,
        current_event_setter=lambda _: None,
    ).make_choice(event_id=event.event_id, revision=2, option_index=1)
    return PlayerState.from_dict(json.loads(player.model_dump_json()))


def test_settled_chapter_choice_calendar_and_relationship_are_visible_together():
    player = _settled()
    player.current_event_data = {"event_description": "未选的新章。"}
    player.day_history[0]["postprocessing"] = {"world": {"guess": "派生猜测"}}
    before = player.model_dump()
    evidence = AssistantEvidence.from_player_state(player)
    rendered = evidence.render()
    assert "请苏敏留下核对纸样" in rendered
    assert "帘纹是旧式的" in rendered
    assert "0690-08-14" in rendered
    assert "叫上掌柜一起追出去" not in rendered
    assert "未选的新章" not in rendered and "派生猜测" not in rendered
    event = next(r for r in evidence.records.values() if r.kind == "committed_event")
    assert event.source_event_id == "daily-first"
    assert event.metadata["player_choice"] == "请苏敏留下核对纸样"
    assert event.metadata["option_number"] == 2
    assert event.metadata["recommendation_selected"] is False
    assert event.metadata["relationship_changes"] == {"苏敏": -3}
    assert evidence.records["timeline:current"].metadata["choice_count"] == 1
    assert evidence.records["state:relationships:苏敏"].metadata["story_date"] == "0690-08-13"
    assert player.model_dump() == before


def test_ledger_summary_never_displaces_the_choice_even_without_daily_history():
    player = {
        "continuity_ledger": {
            "timeline": [
                {
                    "event_id": "w1-r2",
                    "status": "committed",
                    "summary": "窗外下着雨。",
                    "choice": "留在纸坊查账",
                    "week": 1,
                    "round": 2,
                }
            ]
        }
    }
    event = AssistantEvidence.from_player_state(player).records["event:w1-r2"]
    assert "窗外下着雨" in event.fact
    assert event.metadata["player_choice"] == "留在纸坊查账"


@pytest.mark.parametrize(
    "key,value",
    [
        ("event_id", "stale-branch"),
        ("story_date", "0690-08-19"),
        ("choice", "另一条分支的选择"),
        ("day_index", 1),
        ("event_description", "换掉的故事内容"),
    ],
)
def test_mismatched_daily_copy_never_supplements_the_ledger(key, value):
    player = _settled()
    player.day_history[0][key] = value
    evidence = AssistantEvidence.from_player_state(player)
    assert "另一条分支" not in evidence.render()
    assert "换掉的故事" not in evidence.render()
    assert "帘纹是旧式的" not in evidence.render()
    assert "请苏敏留下核对纸样" in evidence.render()


def test_uncommitted_day_cannot_leak_choices_or_details():
    player = _settled()
    player.continuity_ledger["timeline"][0]["status"] = "pending"
    player.continuity_ledger["mutable_states"] = {}
    rendered = AssistantEvidence.from_player_state(player).render()
    assert "请苏敏留下核对纸样" not in rendered
    assert "帘纹" not in rendered


def test_settled_evidence_does_not_import_unsafe_fields_or_lose_safe_choice():
    player = _settled()
    record = player.continuity_ledger["timeline"][0]
    record["summary"] = "账户余额5000元"
    rendered = AssistantEvidence.from_player_state(player).render()
    assert "请苏敏留下核对纸样" in rendered
    assert "5000" not in rendered
    record["choice"] = "账户余额5000元"
    record["summary"] = "纸坊关门了。"
    rendered = AssistantEvidence.from_player_state(player).render()
    assert "纸坊关门了" in rendered and "5000" not in rendered


def _long_game():
    start = date(2026, 1, 1)
    days = []
    for i in range(671):
        story = "他沿旧路回家。" * 48
        if i == 9:
            story += "木匠说暗格里藏着那枚铜钥匙。"
        days.append(
            {
                "event_id": f"ev-{i}",
                "day_index": i,
                "story_date": (start + timedelta(days=i)).isoformat(),
                "event_description": story,
                "choice": f"第{i+1}次记录行程",
                "choice_option_index": 0,
            }
        )
    return {
        "timeline": build_daily_timeline(start_date="2026-01-01", day_index=671),
        "day_history": days,
        "character_settings": {str(i): "次要设定" for i in range(170)},
        "continuity_ledger": {
            "timeline": [
                {
                    "event_id": d["event_id"],
                    "date_info": {"day_index": d["day_index"], "story_date": d["story_date"]},
                    "summary": d["event_description"][:200],
                    "choice": d["choice"],
                    "status": "committed",
                }
                for d in days[-600:]
            ]
        },
    }


@pytest.mark.parametrize(
    "question,expected",
    [
        ("木匠说暗格里藏了什么？", "铜钥匙"),
        ("第352天我选了什么？", "第352次记录行程"),
        ("2026年7月3日我选了什么？", "第184次记录行程"),
        ("我上一次选择是什么？", "第671次记录行程"),
    ],
)
def test_question_selects_early_middle_or_recent_day_in_long_save(question, expected):
    class Provider:
        def generate_completion_json(self, *, system_prompt, **kwargs):
            assert expected in system_prompt
            assert "2027-11-03" in system_prompt
            assert len(system_prompt) < 50_000
            assert (
                sum(line.startswith("[") for line in system_prompt.splitlines())
                <= MAX_EVIDENCE_RECORDS
            )
            return {"reply": "无法确认", "uncertain": True}

    AssistantGroundingService(Provider()).answer(question, _long_game())


class _EvidenceProvider:
    def __init__(self, answer, citation="event:daily-first"):
        self.answer = answer
        self.citation = citation
        self.calls = 0

    def generate_completion_json(self, **kwargs):
        self.calls += 1
        return {"reply": self.answer, "citations": [self.citation], "uncertain": False}


def test_event_question_ending_in_who_is_not_a_name_lookup():
    provider = _EvidenceProvider("验过纸的人是纸坊掌柜。")
    answer = AssistantGroundingService(provider).answer("当时验过纸的人是谁？", _settled())
    assert provider.calls == 1
    assert not answer.uncertain


def test_possessive_phrase_in_scene_recap_is_not_a_new_person():
    provider = _EvidenceProvider("关于黄麻纸的说法，纸坊掌柜认为帘纹是旧式的。")
    answer = AssistantGroundingService(provider).answer("纸坊掌柜说了什么？", _settled())
    assert not answer.uncertain


@pytest.mark.parametrize("when", ["八月十三日", "690 年 8 月 13 日", "0690-08-13"])
def test_equivalent_chinese_and_numeric_dates_can_cite_the_same_chapter(when):
    provider = _EvidenceProvider(f"{when}你选择了请苏敏留下核对纸样。")
    answer = AssistantGroundingService(provider).answer("第一天我选了什么？", _settled())
    assert not answer.uncertain and provider.calls == 1


def test_citation_id_and_unrelated_calendar_numbers_cannot_supply_a_date_or_quantity():
    player = {
        "continuity_ledger": {
            "timeline": [
                {
                    "event_id": "ev-5571",
                    "status": "committed",
                    "summary": "交了图纸。",
                    "date_info": {"story_date": "2026-04-19", "day_number": 13},
                }
            ]
        }
    }
    for claim in ["交了5571份图纸。", "2026年4月13日交了图纸。"]:
        provider = _EvidenceProvider(claim, "event:ev-5571")
        answer = AssistantGroundingService(provider).answer("交图纸了吗？", player)
        assert answer.uncertain and provider.calls == 2


def test_choice_requires_evidence_of_a_selection_not_just_a_scene_or_identity():
    player = _settled()
    provider = _EvidenceProvider("你选择去找苏敏。", "state:relationships:苏敏")
    answer = AssistantGroundingService(provider).answer("昨天我选了什么？", player)
    assert answer.uncertain and provider.calls == 2


def test_current_day_can_be_answered_without_a_scene():
    provider = _EvidenceProvider("今天是0690-08-14，第2天。", "timeline:current")
    answer = AssistantGroundingService(provider).answer("今天是哪天？", _settled())
    assert not answer.uncertain


def test_earlier_branch_or_pending_history_cannot_fill_gap_in_active_ledger():
    player = _long_game()
    row = player["day_history"][420]
    row["status"] = "pending"
    row["choice"] = "不该读到的待定选择"
    row["event_description"] = "不该读到的待定正文"
    del player["continuity_ledger"]["timeline"][420 - 71]
    evidence = AssistantEvidence.from_player_state(player, message="第421天不该读到的内容")
    assert "不该读到" not in evidence.render()


def test_choice_citation_must_be_from_the_requested_day():
    player = _settled()
    player.timeline = build_daily_timeline(start_date="0690-08-13", day_index=2)
    player.continuity_ledger["timeline"].append(
        {
            "event_id": "second",
            "status": "committed",
            "choice": "回去休息",
            "date_info": {"story_date": "0690-08-14", "day_index": 1, "day_number": 2},
        }
    )
    provider = _EvidenceProvider("你选了请苏敏留下核对纸样。")
    answer = AssistantGroundingService(provider).answer("昨天我选了什么？", player)
    assert answer.uncertain


def test_a_question_about_a_prior_relationship_change_reads_that_day_not_just_the_latest():
    player = _settled()
    player.continuity_ledger["mutable_states"]["relationships"]["苏敏"]["fact"] = "最新一次变动 +5"
    provider = _EvidenceProvider("8月13日你和苏敏的关系变化为 -3。")
    result = AssistantGroundingService(provider).answer("第一天和苏敏的关系怎么变了？", player)
    assert result.reply == provider.answer and not result.uncertain


def test_story_reference_to_last_year_does_not_authorize_next_year():
    player = {
        "continuity_ledger": {
            "timeline": [
                {
                    "event_id": "old",
                    "status": "committed",
                    "summary": "当时查的是去年秋天的旧案。",
                }
            ]
        }
    }
    provider = _EvidenceProvider("查的是明年秋天的旧案。", "event:old")
    assert AssistantGroundingService(provider).answer("查的是什么？", player).uncertain


@pytest.mark.parametrize(
    "reply",
    [
        "8月。",
        "0690-08-14",
        "八月十四日。",
        "现在是8月。",
        "现在是八月。",
        "现在是公元690年。",
        "今天是14号。",
        "今天是八月十四日。",
    ],
)
def test_cited_calendar_supports_individual_date_components(reply):
    provider = _EvidenceProvider(reply, "timeline:current")
    assert not AssistantGroundingService(provider).answer("今天几号？", _settled()).uncertain


@pytest.mark.parametrize(
    "claim",
    ["现在是14月。", "今天是8号。", "今天是8月13日。", "现在是公元14年。", "今天寄了8封信。"],
)
def test_calendar_components_are_not_interchangeable_or_evidence_for_counts(claim):
    provider = _EvidenceProvider(claim, "timeline:current")
    assert AssistantGroundingService(provider).answer("今天几号？", _settled()).uncertain


def test_filtered_selection_still_counts_as_a_completed_choice():
    player = _settled("支付10元买书")
    assert not player.continuity_ledger["timeline"][0]["choice"]
    evidence = AssistantEvidence.from_player_state(player)
    assert "10元" not in evidence.render()
    assert evidence.records["timeline:current"].metadata["choice_count"] == 1


@pytest.mark.parametrize(
    "question",
    [
        "第2周第二轮我选了什么？",
        "第2周第2回合我选了什么？",
        "What did I choose in week 2, round 2?",
    ],
)
def test_week_and_round_are_ranked_before_truncation(question):
    player = {
        "continuity_ledger": {
            "timeline": [
                {
                    "event_id": f"w{w}-r{r}",
                    "status": "committed",
                    "week": w,
                    "round": r,
                    "summary": "同一天气。",
                    "choice": "送信" if (w, r) == (1, 1) else "看书",
                }
                for w in range(15)
                for r in range(3)
            ]
        }
    }
    evidence = AssistantEvidence.from_player_state(player, message=question)
    item = evidence.records["event:w1-r1"]
    assert item.metadata["date_info"]["week_number"] == 2
    assert item.metadata["date_info"]["round_number"] == 2
    provider = _EvidenceProvider("第2周第2回合你选了送信。", "event:w1-r1")
    assert not AssistantGroundingService(provider).answer(question, player).uncertain
    unrelated = _EvidenceProvider("你选了看书。", "event:w14-r1")
    assert AssistantGroundingService(unrelated).answer(question, player).uncertain


@pytest.mark.parametrize(
    "question",
    [
        "当时是谁在纸坊验过纸？",
        "那天是谁说帘纹是旧式的？",
        "之前说的苏敏是谁？",
    ],
)
def test_scene_question_does_not_turn_context_before_who_into_a_name(question):
    provider = _EvidenceProvider("纸坊掌柜验过纸，苏敏说要去找师傅。")
    result = AssistantGroundingService(provider).answer(question, _settled())
    assert provider.calls == 1 and not result.uncertain


def test_contextual_name_still_requires_citations_about_that_person():
    provider = _EvidenceProvider("纸坊掌柜验过纸。")
    result = AssistantGroundingService(provider).answer("之前说的李华是谁？", _settled())
    assert result.uncertain and not provider.calls


@pytest.mark.parametrize(
    "prefix,second,expected",
    [("1. ", "2. ", True), ("1、", "2、", True), ("1. ", "9. ", False)],
)
def test_numbered_list_markers_are_not_new_claims(prefix, second, expected):
    player = {
        "continuity_ledger": {
            "timeline": [
                {"event_id": "a", "status": "committed", "summary": "核对纸样。看过帘纹。"}
            ]
        }
    }
    provider = _EvidenceProvider(f"{prefix}核对纸样。\n{second}看过帘纹。", "event:a")
    result = AssistantGroundingService(provider).answer("做了哪些事？", player)
    assert result.uncertain is not expected
    provider = _EvidenceProvider("1. 核对纸样。\n2. 看过12份帘纹。", "event:a")
    assert AssistantGroundingService(provider).answer("做了哪些事？", player).uncertain


def test_first_non_recommended_choice_and_totals_survive_truncation():
    player = _long_game()
    for i, day in enumerate(player["day_history"]):
        day["recommendation_selected"] = i < 9 or i % 2 == 0
    question = "我哪天第一次没有选推荐选项？"
    evidence = AssistantEvidence.from_player_state(player, message=question)
    assert evidence.records["event:ev-9"].metadata["recommendation_selected"] is False
    clock = evidence.records["timeline:current"].metadata
    assert clock["recommendation_skipped_count"] == 331
    assert clock["recommendation_taken_count"] == 340


def test_my_choice_needs_citations_from_the_actual_selection():
    provider = _EvidenceProvider("你选择去找苏敏。", "state:relationships:苏敏")
    result = AssistantGroundingService(provider).answer("我昨天的选择是什么？", _settled())
    assert result.uncertain


@pytest.mark.parametrize("verb", ["就是", "也是", "正是", "便是"])
def test_copula_does_not_become_part_of_the_name(verb):
    player = _settled()
    provider = _EvidenceProvider(f"苏敏{verb}要去找师傅的人。")
    assert not AssistantGroundingService(provider).answer("苏敏是谁？", player).uncertain
    provider = _EvidenceProvider(f"李华{verb}要去找师傅的人。")
    assert AssistantGroundingService(provider).answer("谁要去找师傅？", player).uncertain


def test_calendar_citation_supports_recommendation_totals():
    provider = _EvidenceProvider("你选了推荐项 0 次，没选推荐项 1 次。", "timeline:current")
    result = AssistantGroundingService(provider).answer("按推荐选了几次？", _settled())
    assert not result.uncertain


@pytest.mark.parametrize("question", ["我一共选了几次？", "我选了多少次？"])
def test_aggregate_count_can_cite_calendar_even_if_all_choice_text_is_filtered(question):
    player = _settled("支付10元买书")
    provider = _EvidenceProvider("你一共做了1次选择。", "timeline:current")
    result = AssistantGroundingService(provider).answer(question, player)
    assert not result.uncertain and provider.calls == 1
    assert "10元" not in AssistantEvidence.from_player_state(player, message=question).render()
    # Asking for the selected option, including a mixed question, still needs it.
    for choice_question in ["我选了什么？", "我选了几次，最后我选了什么？"]:
        assert AssistantGroundingService(provider).answer(choice_question, player).uncertain


def test_follow_up_keeps_the_next_settled_scene_separate_from_the_choice_date():
    player = _long_game()
    player["day_history"][1]["event_description"] += "次日抵达码头，才看见挂帆的船。"
    evidence = AssistantEvidence.from_player_state(
        player, message="第一天选了记录行程，接下来发生了什么？"
    )
    assert evidence.target_events == {"ev-0"}
    assert "挂帆的船" in evidence.records["event:ev-1"].fact
    assert "挂帆的船" not in evidence.records["event:ev-0"].fact
    assert evidence.records["event:ev-1"].metadata["date_info"]["story_date"] == "2026-01-02"
    assert "event:ev-670" in evidence.records


@pytest.mark.parametrize("when", ["前一日", "同一日", "后一日", "上一日", "前1日", "第十一日"])
def test_relative_day_and_ordinal_do_not_claim_the_first_of_a_month(when):
    from src.game.assistant_history import unsupported_values

    support = "2026-04-15、2026-04-16，day_number 11，纸坊核对纸样。"
    assert not unsupported_values(f"{when}在纸坊核对纸样。", support)
    assert unsupported_values(f"{when}（4月1日）在纸坊核对纸样。", support)
    assert unsupported_values(f"{when}在纸坊核对了1份纸样。", support)


def test_follow_up_does_not_authorize_a_choice_by_citing_the_next_chapter():
    provider = _EvidenceProvider("你选择了回去休息。", "event:ev-1")
    answer = AssistantGroundingService(provider).answer(
        "第一天我选了什么？接下来发生了什么？", _long_game()
    )
    assert answer.uncertain


def test_relative_day_in_the_source_does_not_authorize_the_first_day_of_the_month():
    from src.game.assistant_history import unsupported_values

    assert unsupported_values("事情发生在1日。", "2026-04-15 她记得前一日还在纸坊。")
