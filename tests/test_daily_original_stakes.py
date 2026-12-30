"""What the writer still knows after a question has been relabelled several times."""

import json
from copy import deepcopy
from datetime import date, timedelta

import pytest

from config.feature_flags import set_feature
from src.ai.daily_scene import scene_direction
from src.game.daily_timeline import build_daily_timeline
from src.game.narrative_manager import NarrativeManager
from src.game.state.player_state import PlayerState
from tests.story_round_transport import round_settings
from config.prompts.story_prompts import get_round_event_prompt

pytestmark = pytest.mark.unit

_ISSUE = "修理铺要不要赔上半年的租金，替学徒保住工作"
_CLUE = "寄修单下沿有一排深浅不同的针眼"
_OFFER = "请师父三天后当面决定是否留下学徒"


def _shop():
    timeline = build_daily_timeline(start_date="2026-01-29", day_index=12)
    player = PlayerState(player_name="林岚", timeline=timeline)
    days = []
    first = {"action": "new", "description": _ISSUE, "importance": "high"}
    for i in range(12):
        changes = []
        if i == 0:
            changes = [first]
        if i in (6, 7, 8, 10):
            changes = [{"action": "continues", "description": _CLUE,
                        "storyline_id": player.pending_storylines[0]["storyline_id"]}]
        NarrativeManager.process_storyline_updates(player, changes, day_index=i)
        days.append(dict(day_index=i, event_id=f"evt-{i}", status="committed",
                         story_date=(date(2026, 1, 29) + timedelta(days=i)).isoformat(),
                         choice=_OFFER if i == 4 else f"交还第{i + 1}件修好的钟",
                         event_description=f"林岚打开第{i + 1}只匣子。",
                         postprocessing={"narrative": {"storyline_updates": changes}},
                         postprocessing_status="complete" if i not in (9, 11) else "pending"))
    player.day_history = days
    assert player.pending_storylines[0]["description"] == _CLUE
    return player


def _plan(player, lang="zh"):
    state = player.to_prompt_context()
    threads = player.pending_storylines
    before = deepcopy((state, threads))
    line = scene_direction(state, {}, "林岚", [], threads, lang)
    assert before == (state, threads)
    return json.loads(line.splitlines()[-1])


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_old_question_and_new_evidence_live_side_by_side_after_reload(lang):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = PlayerState.from_dict(_shop().to_dict())
        player.pending_storylines.extend([
            {"description": f"不相干的存货盘点{i}", "importance": "high"} for i in range(15)
        ])
        prompt = get_round_event_prompt(
            player.to_prompt_context(), lang, 0, "", {}, pending_storylines=player.pending_storylines
        )
        plan = _plan(player, lang)
        assert plan["thread"] == _CLUE and plan["original_stakes"] == {"day": 1, "question": _ISSUE}
        assert _ISSUE in prompt and _CLUE in prompt and "存货盘点" not in prompt
        assert ("阶段性答案" if lang == "zh" else "partial answer") in prompt
        assert ("当前周当前阶段" if lang == "zh" else "next-week plans") not in prompt
        assert ("不要重演" if lang == "zh" else "Do not replay") in prompt
        set_feature("daily_choice_payoff", False)
        legacy = get_round_event_prompt(
            player.to_prompt_context(), lang, 0, "", {}, pending_storylines=player.pending_storylines
        )
        assert _ISSUE not in legacy and "存货盘点" in legacy


@pytest.mark.parametrize("why", ["retracted", "failed", "ambiguous", "other", "id", "resolved", "edited", "closed"])
def test_never_guess_an_origin_from_a_similar_description_or_superseded_day(why):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        day = player.day_history[0]
        update = day["postprocessing"]["narrative"]["storyline_updates"][0]
        thread = player.pending_storylines[0]
        if why == "retracted":
            day["status"] = "retracted"
        elif why == "failed":
            day["postprocessing_status"] = "failed"
        elif why == "ambiguous":
            player.day_history.append(deepcopy(day))
        elif why == "other":
            thread["storyline_id"] = "newer"
        elif why == "id":
            update["storyline_id"] = thread["storyline_id"]
        elif why == "edited":
            update["description"] += "。"
        elif why == "closed":
            thread["status"] = "resolved"
        else:
            player.day_history[8]["postprocessing"]["narrative"]["storyline_updates"][0]["action"] = "resolved"
        plan = _plan(player)
        assert "original_stakes" not in plan
        if why == "closed":
            assert "thread" not in plan


def test_a_relative_promise_keeps_its_original_calendar_day_and_is_not_declared_due():
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        player.day_history[-2]["choice"] = "再次谈起师父的三日之约"
        plan = _plan(player)
        past = {row["day"]: row for row in plan["selected_history"]}
        assert past[5]["date"] == "2026-02-02" and past[5]["days_ago"] == 8
        assert past[5]["choice"] == _OFFER and "ending" not in past[5]
        assert past[11]["days_ago"] == 2 and past[12]["days_ago"] == 1
        assert "due" not in past[5] and "fulfilled" not in past[5]
        player.day_history[4]["status"] = "retracted"
        assert _OFFER not in str(_plan(player))
        player.day_history[4]["status"] = "committed"
        player.day_history[4]["story_date"] = "2026-02-08"
        assert _OFFER not in str(_plan(player))


def test_owed_response_has_priority_over_an_unconnected_persons_plan():
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        cast = [{"name": "古宁"}, {"name": "钟原"}]
        player.day_history[-2]["postprocessing"]["narrative"]["narrative_memory"] = {
            "characters": [{"name": "古宁", "desire": "替学徒担保"},
                           {"name": "钟原", "intention": "卖下隔壁的铺面"}]
        }
        last = player.day_history[-1]
        last.update(event_description="古宁问她愿意拿什么抵押。", choice="请古宁当面作保",
                    effects_applied={"relationships": {"古宁": -11}})
        text = scene_direction(player.to_prompt_context(), {}, "林岚", cast, [], "zh")
        plan = json.loads(text.splitlines()[-1])
        assert plan["supporting_focus"] == "古宁" and "古宁" in plan["motives"]
        assert "initiative" not in plan and "卖下隔壁的铺面" not in text


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_migrated_action_with_a_visible_consequence_is_not_issued_again(lang):
    from config.prompts.story_prompts import build_daily_story_mode_constraint
    from src.game.daily_timeline import migrate_legacy_state

    with round_settings():
        set_feature("daily_choice_payoff", True)
        state = migrate_legacy_state({
            "week": 0, "current_round": 1,
            "round_history": [{"week": 0, "round": 0,
                               "event_description": "师父问她是否愿意拿租金抵债。", "choice": "付清欠账",
                               "story_continuation": "师父收了钱，撕了借据。"}],
        })
        today = build_daily_story_mode_constraint(state, {}, lang)
        assert "师父收了钱" in today
        assert ("从已发生的结果" if lang == "zh" else "Continue from the outcome") in today
        assert ("不要假设已经执行" if lang == "zh" else "Show the chosen action today.") not in today
        state["day_history"][0]["event_description"] = "师父犹豫片刻，仍将借据锁在抽屉里。"
        edited = build_daily_story_mode_constraint(state, {}, lang)
        assert ("从已发生的结果" if lang == "zh" else "Continue from the outcome") not in edited
        assert "师父收了钱" not in edited


def test_old_weekly_prose_does_not_veto_a_new_daily_scene():
    from src.ai.story_generator import StoryGenerator

    with round_settings():
        player = _shop()
        dismissed = "他第一次推开了沿河的那扇窗户。" * 18
        kept = "师父取下了铺子里最后一只金表。" * 18
        player.round_history = [{"event_description": dismissed}]
        player.last_round_full_story = dismissed
        player.day_history[-1]["event_description"] = kept
        state = player.to_prompt_context()
        before = deepcopy(state)
        for flag in (False, True, False):
            set_feature("daily_choice_payoff", flag)
            stories = StoryGenerator._committed_round_stories(state, dismissed)
            assert StoryGenerator._repeats_committed_story(kept, stories)
            assert StoryGenerator._repeats_committed_story(dismissed, stories) is (not flag)
        assert state == before
