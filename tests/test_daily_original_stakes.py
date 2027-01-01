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


@pytest.mark.parametrize("missing", ["withdrawn", "different_revision", "empty", "conflicting"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_a_missing_decision_does_not_create_a_command_to_carry_it_out(missing, lang):
    from config.prompts.story_prompts import build_daily_story_mode_constraint

    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        last = p.day_history[-1]
        last["event_description"] = "学徒交来一只红漆匣子。"
        if missing == "withdrawn":
            last["status"] = "retracted"
        elif missing == "different_revision":
            last["world_projection_identity"] = {"revision": 2}
        elif missing == "empty":
            last["choice"] = ""
        else:
            p.day_history.append(dict(last, revision=4))
        prompt = build_daily_story_mode_constraint(p.to_prompt_context(), {}, lang)
        assert "必须承接昨日选择" not in prompt and "carrying forward the previous choice" not in prompt
        assert "今天要写出的行动" not in prompt and "Show the chosen action today" not in prompt
        assert ("红漆匣子" in prompt) is (missing == "empty")
        assert ("未确认的选择" if lang == "zh" else "unconfirmed choice") in prompt


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("status", ["retracted", "failed", "future", "ambiguous"])
def test_a_withdrawn_progress_report_cannot_take_over_the_scene(status, lang):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        new = "海边的候车室独有的作废消息"
        t = p.pending_storylines[0]
        update = {"storyline_id": t["storyline_id"], "action": "continues", "description": new}
        NarrativeManager.process_storyline_updates(p, [update], day_index=10)
        t.update(overdue=True)
        day = p.day_history[10]
        day["postprocessing"]["narrative"]["storyline_updates"] = [update]
        if status == "retracted":
            day["status"] = "retracted"
        elif status == "future":
            t["last_mentioned_day"] = 13
        elif status == "ambiguous":
            p.day_history.append(dict(day, event_id="other"))
        else:
            day["postprocessing_status"] = "failed"
        before = deepcopy(p.to_dict())
        prompt = get_round_event_prompt(p.to_prompt_context(), lang, 0, "", {}, pending_storylines=p.pending_storylines)
        assert new not in str(_plan(p, lang)) and new not in prompt
        assert p.to_dict() == before


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_long_silence_does_not_force_a_future_appointment_to_happen_today(lang):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        p.pending_storylines[0].update(overdue=True, description="约好明年才把铺子交给学徒")
        prompt = get_round_event_prompt(p.to_prompt_context(), lang, 0, "", {}, pending_storylines=p.pending_storylines)
        assert "约好明年才把铺子交给学徒" in prompt
        assert "必须让事件发生" not in prompt and "Overdue storylines:" not in prompt
        assert ("不代表约期已到" if lang == "zh" else "does not mean it is due") in prompt


def test_recurring_question_allows_contrasting_scenes_and_a_pause_after_a_turn():
    from src.ai.daily_scene import _BEATS

    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        thread = p.pending_storylines[0]
        rhythms = set()
        for count in range(3, 24):
            days = []
            for i in range(count):
                n = {"storyline_updates": [{"action": "continues", "storyline_id": "missing"}]}
                if i in (5, 11, 17):
                    n.update(narrative_memory={"characters": [{"name": "林岚", "change": "setback"}]})
                n["storyline_updates"][0]["storyline_id"] = thread["storyline_id"]
                days.append(dict(day_index=i, choice=f"交还第{i + 1}件寄修品",
                                 postprocessing_status="complete", postprocessing={"narrative": n}))
            thread["last_mentioned_day"] = count - 1
            p.timeline = build_daily_timeline(start_date="2026-01-01", day_index=count)
            p.day_history = days
            text = scene_direction(p.to_prompt_context(), {}, "林岚", [], [thread], "zh")
            if count in (6, 12, 18):
                assert _BEATS["quiet"][0] in text
            rhythms.update(k for k, (zh, _) in _BEATS.items() if zh in text and k != "payoff")
        assert len(rhythms) >= 2


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("replacement", ["missing", "other_id", "other_text", "actual"])
def test_replacement_on_the_same_day_does_not_revive_a_discarded_summary(lang, replacement):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        old = p.day_history[10]
        thread = p.pending_storylines[0]
        unique = "锡盒里的花布被人染成了青色"
        update = dict(action="continues", storyline_id=thread["storyline_id"], description=unique)
        NarrativeManager.process_storyline_updates(p, [update], day_index=10)
        old["postprocessing"]["narrative"]["storyline_updates"] = [update]
        old["status"] = "retracted"
        latest = deepcopy(old)
        latest.update(event_id="another", status="committed")
        changes = latest["postprocessing"]["narrative"]["storyline_updates"]
        if replacement == "missing":
            changes.clear()
        elif replacement == "other_id":
            changes[0]["storyline_id"] = "sibling"
        elif replacement == "other_text":
            changes[0]["description"] = "钟表铺换了一道门"
        p.day_history.insert(11, latest)
        prompt = get_round_event_prompt(p.to_prompt_context(), lang, 0, "", {}, pending_storylines=p.pending_storylines)
        for text in (prompt, str(_plan(p, lang))):
            assert (unique in text) is (replacement == "actual")


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_intervening_original_terms_and_dates_survive_a_misleading_summary(lang):
    # An extraction may paraphrase "above" as "at". It cannot create or move a deadline.
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        days = player.day_history
        issue = "水到刻度就放行" if lang == "zh" else "Passage at the mark"
        terms = "三天后复核。水过刻度才放行。" if lang == "zh" else "Check in three days. Only pass above the mark."
        # Neither the first day nor a recent, high-impact landmark.
        from src.game.narrative_manager import daily_storyline_id
        sid = daily_storyline_id(1, issue)
        days[1]["event_description"] = terms
        days[1]["postprocessing"]["narrative"]["storyline_updates"] = [
            {"action": "new", "description": issue},
        ]
        days[10]["postprocessing"]["narrative"]["storyline_updates"] = [
            {"action": "continues", "storyline_id": sid, "description": _CLUE},
        ]
        player.pending_storylines = [
            dict(storyline_id=sid, description=_CLUE, importance="high", last_mentioned_day=10)
        ]
        plan = _plan(player, lang)
        assert plan["original_stakes"] == {"day": 2, "question": issue}
        source = next(row for row in plan["selected_history"] if row["day"] == 2)
        assert source["ending"] == terms
        assert source["date"] == "2026-01-30" and source["days_ago"] == 11
        assert sum(row["day"] == 2 for row in plan["selected_history"]) == 1
        line = scene_direction(player.to_prompt_context(), {}, "林岚", [], player.pending_storylines, lang)
        assert ("摘要不能改写" if lang == "zh" else "Summaries cannot change") in line
        assert line.index(issue) < line.index(terms)
        # A late, withdrawn source cannot lend authority to a paraphrase.
        days[1]["postprocessing_status"] = "pending"
        plan = _plan(player, lang)
        assert "original_stakes" not in plan
        assert terms not in json.dumps(plan, ensure_ascii=False)


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("variant", ["denial", "mirror", "middle", "unchanged"])
def test_prior_agreement_excerpts_do_not_reverse_or_borrow_terms(lang, variant):
    from src.game.narrative_manager import daily_storyline_id

    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        zh = lang == "zh"
        question = "刻度处放行的约定" if zh else "Passage at the mark"
        allowed = "准在刻度处放行。" if zh else "allow passage at the mark."
        denial = ("绝不" if zh else "Never ") + allowed
        noise = "木桨到了。" if zh else "An oar arrived. "
        source = player.day_history[1]
        source["event_description"] = denial
        source["postprocessing"]["narrative"]["storyline_updates"] = [
            {"action": "new", "description": question}
        ]
        if variant == "denial":
            suffix = (allowed + noise * 50)[:134] + ("。" if zh else ".")
            source["event_description"] = noise * 100 + denial[:-len(allowed)] + suffix
        if variant == "middle":
            source["event_description"] = "\n\n".join([noise * 40, denial, noise * 40])
        if variant == "mirror":
            source.pop("event_id")
            mirror = dict(source, choice="卸货", event_description="他把船开到了东岸。", postprocessing={})
            player.day_history.insert(2, mirror)
        player.pending_storylines = [dict(
            storyline_id=daily_storyline_id(1, question),
            description=question if variant == "unchanged" else _CLUE,
            importance="high", last_mentioned_day=10,
        )]
        plan = _plan(player, lang)
        rows = [r for r in plan["selected_history"] if r["day"] == 2]
        if variant == "denial":
            assert all(not r.get("ending", "").startswith(allowed) for r in rows)
        elif variant == "mirror":
            assert all("东岸" not in str(r) for r in rows)
            assert "original_stakes" not in plan or any(denial in str(r) for r in rows)
        else:
            assert len(rows) == 1 and rows[0]["days_ago"] == 11
            assert denial in str(rows[0])


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_prompt_never_quotes_a_revoked_notice_without_its_following_correction(lang):
    with round_settings():
        set_feature("daily_choice_payoff", True)
        player = _shop()
        zh = lang == "zh"
        order = _ISSUE + ("。准在刻度处放行。" if zh else ". Allow passage at the mark.")
        reversal = "下午撤销，必须高于水线。" if zh else "Revoked that afternoon. Water must be higher."
        padding = ("两条船靠了岸。" if zh else "The crew went home. ") * 130
        source = player.day_history[0]
        source["event_description"] = "\n\n".join((padding, order, reversal, "天色暗了。"))
        first = _plan(player, lang)["selected_history"][0]
        assert order in str(first) and reversal in str(first)
        # The order must never be quoted alone, even when the source grows.
        source["event_description"] = "\n\n".join((padding, order, padding, reversal))
        rendered = str(_plan(player, lang)["selected_history"][0])
        assert order not in rendered or reversal in rendered


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_cacheable_prefix_never_turns_a_refusal_into_permission(lang):
    from src.ai.long_story_context import LongStoryContextBuilder

    with round_settings():
        player = _shop()
        allow = "准在刻度处放行。" if lang == "zh" else "allow passage at the mark."
        prefix = "绝不" if lang == "zh" else "Never "
        tail = allow + ("人" if lang == "zh" else "x") * (68 - len(allow))
        player.day_history[1]["event_description"] = ("a" * 500) + prefix + tail
        builder = LongStoryContextBuilder()
        set_feature("daily_choice_payoff", False)
        assert "…" + allow in builder.build(player).history_prefix
        set_feature("daily_choice_payoff", True)
        current = builder.build(player).history_prefix
        assert "…" + allow not in current
        assert player.day_history[1]["choice"] in current


@pytest.mark.parametrize("separator", ["\n\n", "\r\n\r\n", "\n   \n", "\r\n \t\r\n"])
@pytest.mark.parametrize("limit", [68, 180, 900])
def test_exactly_fitting_final_paragraph_keeps_its_condition(limit, separator):
    from src.ai.prompt_sanitizer import saved_story_ending

    refusal = "绝不准放行。" + "甲" * (limit - len("绝不准放行。"))
    before = "众人已经到齐。"
    assert saved_story_ending(before + separator + refusal, limit) == refusal
    assert saved_story_ending(before + separator + refusal, limit - 1) == ""
    assert saved_story_ending(before + "\n" + refusal, limit) == ""


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("path", ["ordinary", "scheduled", "options"])
def test_long_source_terms_survive_applied_projection_and_bad_summary(lang, path):
    from config.prompts.story_prompts import get_options_only_prompt
    from src.game.scheduled_events import ScheduledEvent
    from src.game.world_projection_state import initialize_legacy_projection_baseline
    from tests.test_scheduled_scene_progress import _render

    with round_settings():
        set_feature("daily_choice_payoff", True)
        set_feature("daily_world_projection_v1", True)
        p = _shop()
        zh = lang == "zh"
        terms = "三日后才把钥匙给学徒，今天只交账本。" if zh else "Give him the keys in three days. Only the bills change hands today."
        later = "午后改约，要等七日。" if zh else "In the afternoon they agreed to wait seven days instead."
        padding = ("雨声渐渐止住了。" if zh else "Gradually the rain stopped. ") * 137
        story = "\n\n".join([terms, padding, later])
        p.day_history[0]["event_description"] = story
        p.scheduled_events = [ScheduledEvent(
            description="核对账本", scheduled_date=p.timeline["current_date"], event_hint="NEVER_EXECUTED",
        ).to_dict()]
        for record in p.day_history:
            record.update(revision=1, choice_option_index=0, options=[
                {"text": label} for label in (record["choice"], "绕道", "先回家")
            ])
        assert initialize_legacy_projection_baseline(p)
        assert p.world_projection_state["applied_through_day_index"] == 11
        p = PlayerState.from_dict(p.to_dict())

        def render():
            state = p.to_prompt_context()
            if path == "scheduled":
                return _render(p, lang)
            if path == "options":
                return get_options_only_prompt("门没开。" if zh else "The door was shut.", state, {}, lang)
            return get_round_event_prompt(state, lang, 0, "", {}, pending_storylines=p.pending_storylines)

        text = render()
        assert text.count(terms) == 1 and text.count(later) == 1
        assert "NEVER_EXECUTED" not in text
        p.day_history[0]["postprocessing_status"] = "failed"
        assert terms not in render()
        p.day_history[0]["postprocessing_status"] = "complete"
        p.day_history[0]["status"] = "superseded"
        assert terms not in render()


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("change", ["continues", "later_note", "other", "pending", "length", "already_shown"])
def test_a_later_amendment_is_not_overruled_by_the_initial_scene(lang, change):
    from config.prompts.story_prompts import get_options_only_prompt
    from src.game.scheduled_events import ScheduledEvent
    from tests.test_scheduled_scene_progress import _render

    with round_settings():
        set_feature("daily_choice_payoff", True)
        set_feature("daily_world_projection_v1", True)
        p = _shop()
        zh = lang == "zh"
        old = "门闩涂绿漆就准开仓。" if zh else "Open the granary when the bar is green."
        amended = "前令已经作废。只有两人都到场才能开仓。" if zh else "The old rule is void. Both have to attend to open the granary."
        filler = ("河面起了雾。" if zh else "Mist fell. ") * 74
        original = old if change != "length" else old + filler * 18
        p.day_history[0]["event_description"] = original
        middle = p.day_history[7]
        amended_text = "\n\n".join((filler, amended, filler))
        middle["event_description"] = amended_text
        if change == "pending":
            middle["postprocessing_status"] = "pending"
        if change == "other":
            middle["postprocessing"]["narrative"]["storyline_updates"][0]["storyline_id"] = "another"
        if change == "later_note":
            p.day_history[10]["event_description"] = "讨论仓租。" if zh else "They discussed storage fees."
        p.scheduled_events = [ScheduledEvent(
            description="复核旧约", scheduled_date=p.timeline["current_date"],
        ).to_dict()]
        p.world_projection_state = {"applied_through_day_index": 11}
        state = p.to_prompt_context()
        other = amended_text if change == "already_shown" else ""
        text = get_round_event_prompt(state, lang, 0, other, {}, pending_storylines=p.pending_storylines)
        menu = get_options_only_prompt("门没开。" if zh else "No one opened the door.", state, {}, lang)
        expected = change not in ("pending", "other")
        for output in (text, menu, _render(p, lang)):
            assert output.count(amended) == int(expected)
            if change == "length":
                assert old not in output
            else:
                assert old in output
        assert middle["event_description"] == amended_text


@pytest.mark.parametrize("n", [5, 6, 12])
def test_old_permission_does_not_return_via_a_separate_history_budget(n):
    from src.ai.long_story_context import LongStoryContextBuilder
    from src.game.continuity_ledger import ContinuityLedger
    from src.game.daily_writing_history import writing_days
    from config.prompts.story_prompts import get_options_only_prompt

    with round_settings():
        set_feature("daily_choice_payoff", True)
        p = _shop()
        p.day_history = p.day_history[:n]
        p.timeline = build_daily_timeline(start_date="2026-01-29", day_index=n)
        old = "只要点头就可以交钥匙了。"
        changed = "口头答应不算，钥匙还由老人保管。"
        sid = p.pending_storylines[0]["storyline_id"]
        for i, day in enumerate(p.day_history):
            part = f"院子里有第{i}棵树。" * 57
            body = part + ("\n\n" + changed if i == 1 else "") + "\n\n" + part
            day["event_description"] = body + "\n\n" + (old if i == 0 else f"第{i}位客人告辞。")
            if i:
                day["postprocessing_status"] = "complete"
                day["postprocessing"]["narrative"]["storyline_updates"] = [
                    {"action": "continues", "storyline_id": sid}
                ]
        ledger = ContinuityLedger({"timeline": [{"event_id": day["event_id"]} for day in p.day_history]})
        ledger.project_writing_days(writing_days(p.timeline, p.day_history), p.day_history)
        hard = ledger.build_constraints_text("zh")
        prefix = LongStoryContextBuilder().build(p).history_prefix
        menu = get_options_only_prompt("老人走出院子。", p.to_prompt_context(), {}, "zh")
        for context in (hard, prefix, menu):
            assert old not in context or changed in context
        assert p.day_history[-2]["choice"] in hard and p.day_history[0]["choice"] in prefix
        assert f"第{n - 1}位客人告辞。" in hard

        # Losing an old chapter must not restore it by way of its summary.
        from src.game.narrative_manager import daily_storyline_id

        question = old + "若临时反悔，谁赔客人？"
        new_id = daily_storyline_id(0, question)
        first = p.day_history[0]["postprocessing"]["narrative"]["storyline_updates"][0]
        first["description"] = question
        p.pending_storylines[0].update(storyline_id=new_id, last_mentioned_day=n - 1)
        for day in p.day_history[1:]:
            day["postprocessing"]["narrative"]["storyline_updates"][0]["storyline_id"] = new_id
        for description in (_CLUE, question):
            p.pending_storylines[0]["description"] = description
            plan = _plan(p)
            assert old not in str(plan) or changed in str(plan)
            assert "original_stakes" not in plan or changed in str(plan)
            assert plan["thread_started_day"] == 1
