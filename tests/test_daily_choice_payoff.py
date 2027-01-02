"""Daily consequences reach the writer without spending another generation."""

import json
from copy import deepcopy

import pytest

from config.feature_flags import FEATURE_DEFAULTS, set_feature
from config.prompts.story_prompts import get_options_only_prompt, get_round_event_prompt
from src.ai.daily_scene import _BEATS
from src.game.daily_timeline import build_daily_timeline
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit
_FLAG = "daily_choice_payoff"
_ACTION = "核对寄修单的签名"
_STORY = (
    "林岚在店里摊开寄修单，照着原件一笔一画地核对。两处签名分明出自两个人。\n\n"
    "她把收据交给客人。客人认下了右边的签名，却把左边的那半张推回柜台。"
)
_OPTIONS = json.dumps({"options": [
    {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
    for i, text in enumerate(("请客人当场补签", "按原件拒绝交付", "暂扣手表联系寄件人"))
]}, ensure_ascii=False)


def _days(size, effects):
    return [
        dict(day_index=i, event_id=f"source-{i}", choice=_ACTION,
             event_description=f"第{i + 1}封寄修单到了。", effects_applied=effects)
        for i in range(size)
    ]


def _scene(days, lang="zh", *, threads=None, quality="expert"):
    state = dict(player_name="林岚" if lang == "zh" else "Mara", day_history=days,
                 timeline=build_daily_timeline(start_date="2026-01-01", day_index=len(days)))
    original = deepcopy(state)
    prompt = get_round_event_prompt(
        state, lang, 0, "", {}, pending_storylines=threads, quality_level=quality
    )
    assert state == original
    return prompt


@pytest.mark.parametrize("change", [{"mood": -10}, {"relationships": {"周芸": 12}}])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_choice_effects_do_not_assign_the_pace_of_every_scene(change, lang):
    with round_settings():
        set_feature(_FLAG, True)
        quiet = _BEATS["quiet"][int(lang == "en")]
        history = _days(23, change)
        calmer = _days(23, {"mood": -9} if "mood" in change else {"relationships": {"周芸": 9}})
        pauses = [quiet in _scene(history[:n], lang) for n in range(1, 24)]
        assert not all(pauses)
        assert pauses == [quiet in _scene(calmer[:n], lang) for n in range(1, 24)]
        assert _scene(history, lang) == _scene(deepcopy(history), lang)


@pytest.mark.parametrize("level", ["fast", "expert", "master"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_follow_through_is_distinct_from_making_tomorrows_decision(level, lang):
    days = _days(23, {"mood": 11})
    with round_settings():
        set_feature(_FLAG, True)
        line = {"storyline_id": "owner", "description": "寄修单归谁", "importance": "high", "overdue": True}
        prompt = _scene(days, lang, threads=[line], quality=level)
        assert _BEATS["reckoning"][int(lang == "en")] in prompt
        assert _ACTION in prompt
        assert ("今天就写出" if lang == "zh" else "Show today") in prompt
        state = dict(timeline=build_daily_timeline(start_date="2026-01-01", day_index=23), day_history=days)
        choices = get_options_only_prompt(_STORY, state, {}, lang)
        assert ("已经改变的处境" if lang == "zh" else "changed situation") in choices


def test_sdk_receives_one_direction_even_after_a_large_shift():
    review = json.dumps({"issues": [], "should_retry": False})
    with round_settings(), round_transport(_STORY, review, _OPTIONS, day=23, quality="master") as session:
        generate, args, tracker, requests, chunks = session
        set_feature(_FLAG, True)
        args["player_state"]["day_history"] = _days(23, {"mood": 10})
        args["pending_storylines"] = [
            {"description": "寄修单的归属", "importance": "high", "overdue": True}
        ]
        result = generate(**args)
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 1)
    assert len(requests) == 3 and result.event_description == "".join(chunks) == _STORY
    writer, _, options = [req["messages"][-1]["content"] for req in requests]
    assert _ACTION in writer and _BEATS["reckoning"][0] in writer
    assert "从一件日常小事落笔" not in writer and "【节奏干预】" not in writer
    assert "今天就写出" in writer and "已经改变的处境" in options
    assert "明天仍能做" in options and "transition_text" not in options
    assert "今天约好的" in writer and "不预写明天" in writer


def test_switch_preserves_legacy_prompt_and_opening():
    assert FEATURE_DEFAULTS[_FLAG] is False
    with round_settings():
        set_feature(_FLAG, False)
        old = _scene(_days(23, {"mood": 10}))
        opening = _scene([])
        weekly = get_round_event_prompt({"week": 2}, "zh", 0, "", {})
        assert _BEATS["quiet"][0] in old and "今天就写出" not in old
        set_feature(_FLAG, True)
        assert _scene([]) == opening
        assert get_round_event_prompt({"week": 2}, "zh", 0, "", {}) == weekly
        set_feature(_FLAG, False)
        assert old == _scene(_days(23, {"mood": 10}))


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_repeated_mentions_select_an_open_question_over_an_unrelated_high_priority(lang):
    history = _days(23, {"mood": -15})
    for day in history[-2:]:
        day.update(postprocessing_status="complete", postprocessing={"narrative": {
            "storyline_updates": [{"storyline_id": "signature", "action": "continues"}],
            "narrative_memory": {"characters": [{"name": "林岚", "change": "setback"}]},
        }})
    threads = [
        {"storyline_id": key, "description": text, "importance": "high"}
        for key, text in (("shop", "店面续约"), ("signature", "核实第二份签名"))
    ]
    with round_settings():
        set_feature(_FLAG, True)
        p = _scene(history, lang, threads=threads)
        assert '"thread":"核实第二份签名"' in p
        assert ("阶段性答案" if lang == "zh" else "partial answer") in p
        threads[0]["overdue"] = True
        assert '"thread":"店面续约"' in _scene(history, lang, threads=threads)
        del threads[0]["overdue"]
        history[-2]["postprocessing_status"] = "pending"
        assert '"thread":"店面续约"' in _scene(history, lang, threads=threads)
        assert '"thread":"核实第二份签名"' not in _scene(history, lang, threads=threads[:1])


def test_repeated_setbacks_still_allow_progress_after_a_pause():
    history = _days(23, {"mood": 0})
    for day in history:
        day.update(postprocessing_status="complete", postprocessing={"narrative": {
            "narrative_memory": {"characters": [{"name": "林岚", "change": "setback"}]},
        }})
    with round_settings():
        set_feature(_FLAG, True)
        assert _BEATS["quiet"][0] in _scene(history[:1])
        assert not all(_BEATS["quiet"][0] in _scene(history[:n]) for n in range(2, 24))


def test_prefetch_never_crosses_prompt_rollout_in_either_direction():
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch import _matches_committed_source
    from src.services.daily_recommended_prefetch_repository import same_prefetch_source
    from tests.test_daily_recommended_prefetch import _settled_source

    with round_settings():
        set_feature(_FLAG, False)
        settled, baseline = _settled_source()
        set_feature(_FLAG, True)
        _, pilot = _settled_source()
        assert len(pilot) == len(baseline) == 128 and pilot != baseline
        task = DailyRecommendedPrefetch(event_id="day-0-event", revision=1, day_index=0,
                                        option_index=1, status="story_ready")
        for active, active_key, other in ((True, pilot, baseline), (False, baseline, pilot)):
            set_feature(_FLAG, active)
            task.state_fingerprint = other
            assert not same_prefetch_source(task, active_key)
            assert not _matches_committed_source(task, settled.day_history, settled.timeline)
            task.state_fingerprint = baseline[64:]
            assert same_prefetch_source(task, active_key) is (not active)
            task.state_fingerprint = active_key
            assert same_prefetch_source(task, active_key)
            assert _matches_committed_source(task, settled.day_history, settled.timeline)


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("mutation", ["retracted", "future", "duplicate", "date", "cleared", "alias"])
def test_only_the_settled_yesterday_drives_the_writer_and_menu(lang, mutation):
    from config.prompts.story_prompts import build_daily_story_mode_constraint
    from src.ai.long_story_context import LongStoryContextBuilder
    from src.ai.daily_scene import writing_choice_outcome

    days = _days(3, {"mood": 10})
    days[1]["choice"] = "别把前天当作昨天"
    days[-1].update(choice="昨日分支独有选择", event_description="昨日分支独有正文")
    if mutation == "retracted":
        days[-1]["status"] = "retracted"
    elif mutation == "future":
        days[-1]["day_index"] = 4
    elif mutation == "duplicate":
        days.append(dict(days[-1], event_id="conflict", choice="另一份答复"))
    elif mutation == "date":
        days[-1]["story_date"] = "2026-01-07"
    else:
        days[-1]["choice_text"] = days[-1].pop("choice")
        if mutation == "cleared":
            days[-1]["choice"] = ""
    state = dict(day_history=days, timeline=build_daily_timeline(start_date="2026-01-01", day_index=3))
    original = deepcopy(state)
    with round_settings():
        set_feature(_FLAG, True)
        previous = build_daily_story_mode_constraint(state, {}, lang)
        writer = get_round_event_prompt(state, lang, 0, "", {})
        options = get_options_only_prompt(_STORY, state, {}, lang)
        prefix = LongStoryContextBuilder().build(state).history_prefix
        assert writing_choice_outcome(state) is (mutation == "alias")
        for p in (previous, writer, options, prefix):
            assert ("昨日分支独有选择" in p) is (mutation == "alias")
            assert "另一份答复" not in p
            if mutation not in ("cleared", "alias"):
                assert "昨日分支独有正文" not in p
        assert "别把前天当作昨天" not in previous
    assert state == original


@pytest.mark.parametrize("mutation", ["retracted", "future", "duplicate", "same_record"])
def test_the_same_open_thread_must_be_observed_on_distinct_settled_days(mutation):
    days = _days(3, {})
    change = {"storyline_id": "signature", "action": "continues"}
    for day in days[-2:]:
        day.update(postprocessing_status="complete", postprocessing={"narrative": {
            "storyline_updates": [change, change],
        }})
    if mutation == "retracted":
        days[-2]["status"] = "retracted"
    elif mutation == "future":
        days[-2]["day_index"] = 8
    elif mutation == "duplicate":
        days[-2]["day_index"] = 2
    else:
        days[-2]["postprocessing_status"] = "pending"
    with round_settings():
        set_feature(_FLAG, True)
        p = _scene(days, threads=[{"storyline_id": "signature", "description": "签名"}])
        assert "阶段性答案" not in p


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_old_deprioritized_question_does_not_override_a_live_one(lang):
    with round_settings():
        set_feature(_FLAG, True)
        stale = {"storyline_id": "lease", "description": "旧时租约", "overdue": True, "importance": "medium"}
        active = {"storyline_id": "signature", "description": "核对签名", "importance": "high"}
        days = _days(63, {"mood": 10})
        prompt = _scene(days, lang, threads=[stale, active])
        assert '"thread":"核对签名"' in prompt
        assert _BEATS["reckoning"][int(lang == "en")] not in prompt
        assert _BEATS["reckoning"][int(lang == "en")] not in _scene(days, lang, threads=[stale])


@pytest.mark.parametrize("invalid", ["status", "index", "task_index", "day_index", "revision"])
def test_prefetch_requires_committed_source_types(invalid):
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch import _matches_committed_source
    from tests.test_daily_recommended_prefetch import _settled_source

    with round_settings():
        set_feature(_FLAG, True)
        settled, key = _settled_source()
        task = DailyRecommendedPrefetch(event_id="day-0-event", revision=1, day_index=0,
                                        option_index=1, state_fingerprint=key)
        assert _matches_committed_source(task, settled.day_history, settled.timeline)
        source = settled.day_history[-1]
        if invalid == "task_index":
            task.option_index = True
        elif invalid == "index":
            source["choice_option_index"] = True
        elif invalid == "status":
            source["status"] = "retracted"
        else:
            source[invalid] = invalid == "revision"
        assert not _matches_committed_source(task, settled.day_history, settled.timeline)


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("index", [0, 1])
def test_confirmed_option_precedes_stale_alias_in_all_day_prompts(index, missing):
    from config.prompts.story_prompts import build_daily_story_mode_constraint
    from src.ai.long_story_context import LongStoryContextBuilder
    from src.game.round.daily_choice_processor import project_daily_choice
    from tests.test_daily_recommended_prefetch import _state, _event

    with round_settings():
        set_feature(_FLAG, True)
        event = _event()
        state = project_daily_choice(_state(), event, option_index=index).state.to_prompt_context()
        record = state["day_history"][-1]
        record.update(choice=None, choice_text="废弃别名")
        if missing:
            del record["choice"]
        for prompt in (
            build_daily_story_mode_constraint(state, {}, "zh"),
            get_round_event_prompt(state, "zh", 0, "", {}),
            get_options_only_prompt(_STORY, state, {}, "zh"),
            LongStoryContextBuilder().build(state).history_prefix,
        ):
            assert event.options[index].text in prompt
            assert event.options[1 - index].text not in prompt and "废弃别名" not in prompt


@pytest.mark.parametrize("field", ["revision", "day_index", "event_id", "story_date", "alias", "missing_start"])
def test_conflicting_source_identity_cannot_supply_the_writers_action(field):
    from src.ai.daily_scene import writing_choice_outcome
    from tests.test_daily_recommended_prefetch import _settled_source

    with round_settings():
        set_feature(_FLAG, True)
        settled, _ = _settled_source()
        state = settled.to_prompt_context()
        assert writing_choice_outcome(state)
        row = state["day_history"][-1]
        if field == "story_date":
            row["story_date"] = False
        elif field == "alias":
            del row["choice"]
            row.update(choice_text="未证实的回答", choice_option_index=False)
        elif field == "missing_start":
            del state["timeline"]["start_date"]
            row["story_date"] = "2026-01-01"
        else:
            row["world_projection_identity"][field] = "conflict"
        assert not writing_choice_outcome(state)


@pytest.mark.parametrize("level", ["fast", "expert", "master"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_payoff_keeps_the_actor_and_saves_the_new_decision_for_later(level, lang):
    from config.prompts.story_prompts import build_daily_story_mode_constraint

    days = _days(1, {})
    days[0]["choice"] = "我亲自去讨工钱" if lang == "zh" else "I will ask for their wages in person."
    state = dict(timeline=build_daily_timeline(start_date="2026-01-01", day_index=1), day_history=days)
    stale = "明天一早跟我走" if lang == "zh" else "Come with me tomorrow morning"
    agent = "别让旁人替主角办完" if lang == "zh" else "Do not let a bystander do it"
    result = "因今天的结果才出现" if lang == "zh" else "made possible by today's outcome"
    with round_settings():
        set_feature(_FLAG, False)
        base = _scene(days, lang, quality=level)
        assert (stale in base) is (level != "fast")
        assert result not in build_daily_story_mode_constraint(state, {}, lang)
        set_feature(_FLAG, True)
        assert stale not in _scene(days, lang, quality=level)
        tail = build_daily_story_mode_constraint(state, {}, lang)
        assert agent in tail and days[0]["choice"] in tail and result in tail
        # Already written continuations must not be played out a second time.
        days[0]["legacy_story_continuation"] = days[0]["event_description"]
        migrated = build_daily_story_mode_constraint(state, {}, lang)
        assert agent not in migrated and result in migrated
        days[0]["choice"] = ""
        uncertain = build_daily_story_mode_constraint(state, {}, lang)
        assert result not in uncertain and agent not in uncertain
        assert agent not in build_daily_story_mode_constraint(
            {"timeline": build_daily_timeline(start_date="2026-01-01", day_index=0)}, {}, lang,
        )


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("day", [0, 1])
def test_menu_is_an_overnight_decision_only_for_daily_stories(lang, day):
    zh = lang == "zh"
    state = dict(timeline=build_daily_timeline(start_date="2026-01-01", day_index=day),
                 day_history=_days(day, {}))
    with round_settings():
        set_feature(_FLAG, False)
        weekly = get_options_only_prompt(_STORY, {}, {}, lang)
        initial = get_options_only_prompt(_STORY, state, {}, lang)
        instant = "此刻能采取" if zh else "there and then"
        assert instant in initial and "transition_text" in initial
        set_feature(_FLAG, True)
        assert get_options_only_prompt(_STORY, {}, {}, lang) == weekly
        menu = get_options_only_prompt(_STORY, state, {}, lang)
        assert instant not in menu
        assert ("明天仍能做" if zh else "still possible tomorrow") in menu
        assert ("明天执行时" if zh else "when carried out tomorrow") in menu
        assert ("代价写进行动" if zh else "at stake") in menu
        assert ("前提要写成条件" if zh else "premises conditional") in menu
        assert "transition_text" not in menu
        example = json.loads(menu.splitlines()[-1])
        assert example["settled"] and example["open"]
        assert len(example["options"]) == 3
        assert sum(o["likely_choice"] for o in example["options"]) == 1
        if day:
            from config.prompts.story_prompts import build_daily_story_mode_constraint

            writer = build_daily_story_mode_constraint(state, {}, lang)
            assert ("今天约好的" if zh else "due today") in writer
            assert ("一夜" if zh else "overnight") in writer
        set_feature(_FLAG, False)
        assert get_options_only_prompt(_STORY, state, {}, lang) == initial


def test_private_status_in_a_menu_response_never_becomes_a_story_or_a_transition():
    response = json.dumps(
        {"settled": "INTERNAL_DONE", "unconfirmed": "INTERNAL_DOUBT", "open": "INTERNAL_DECISION", **json.loads(_OPTIONS)},
        ensure_ascii=False,
    )
    with round_settings(), round_transport(_STORY, response, day=1, quality="fast") as session:
        generate, args, tracker, requests, chunks = session
        set_feature(_FLAG, True)
        args["player_state"]["day_history"] = _days(1, {})
        result = generate(**args)
    assert "INTERNAL_" not in result.model_dump_json()
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 0, 1)
    assert "".join(chunks) == _STORY and result.event_description == _STORY
    assert len(result.options) == 3 and len(requests) == 2


def test_review_separates_the_chosen_terms_from_proof_of_success_on_the_correct_date():
    review = json.dumps({"issues": [], "should_retry": False})
    choice = "先请客人到店，等她亲自签字才能交货"
    with round_settings(), round_transport(_STORY, review, _OPTIONS, day=1, quality="expert") as session:
        generate, args, tracker, requests, _ = session
        set_feature(_FLAG, True)
        state = args["player_state"]
        state["day_history"] = [dict(_days(1, {})[0], choice=choice)]
        generate(**args)
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 1)
    writer, check, _ = [r["messages"][-1]["content"] for r in requests]
    assert "行动条件" in writer and "后续" in writer
    assert choice in check and "2026-08-13" in check and "2026-08-12" in check
    assert "行动条件" in check and "受阻" in check and "逐字" in check


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_condition_review_uses_only_an_unambiguous_settled_yesterday(lang):
    from src.ai.daily_scene import daily_review_context

    terms = 'Meet Sam "alone" before unlocking the gallery.'
    old = dict(_days(1, {})[0], choice=terms)
    clock = build_daily_timeline(start_date="2024-02-28", day_index=1)
    state = dict(timeline=clock, day_history=[old])
    with round_settings():
        set_feature(_FLAG, False)
        assert not daily_review_context(state, lang)
        set_feature(_FLAG, True)
        before = deepcopy(state)
        check = daily_review_context(state, lang)
        assert json.dumps(terms) in check and "2024-02-29" in check and "2024-03-01" in check
        assert ("行动条件" if lang == "zh" else "Chosen terms") in check
        assert state == before
        for history in (
            [], [dict(old, status="pending")], [dict(old, day_index=1)],
            [old, dict(old, event_id="other", choice="another choice")],
            [dict(old, story_date="2024-02-26")], [dict(old, choice="A" * 9000 + " only if paid")],
            [dict(old, legacy_story_continuation=old["event_description"])],
        ):
            assert not daily_review_context(dict(state, day_history=history), lang)
        assert not daily_review_context(dict(state, timeline={"version": 1}), lang)
        for corrupt in ({"current_date": "2024-03-02"}, {"start_date": "bad"}, {"start_date": "9999-12-30"}):
            assert not daily_review_context(dict(state, timeline={**clock, **corrupt}), lang)


def test_inconsistent_start_type_cannot_relabel_an_old_selection_as_yesterday():
    from src.ai.daily_scene import daily_review_context, writing_choice_outcome

    state = {
        "timeline": dict(build_daily_timeline(start_date="2024-02-28", day_index=1), start_date=20240228),
        "day_history": [dict(_days(1, {})[0], story_date="2024-02-26")],
    }
    with round_settings():
        set_feature(_FLAG, True)
        assert not writing_choice_outcome(state)
        assert not daily_review_context(state, "zh")


@pytest.mark.parametrize("level", ["fast", "expert", "master"])
@pytest.mark.parametrize("source", ["accepted", "missing", "legacy", "disabled", "standard"])
def test_the_writer_treats_an_accepted_condition_as_part_of_the_act_without_promoting_user_text(level, source):
    from src.ai.budgets import GenerationCallTracker, resolve_daily_round_budget

    review = json.dumps({"issues": [], "should_retry": False})
    replies = [_STORY, _OPTIONS] if level == "fast" else [_STORY, review, _OPTIONS]
    choice = "只在商家当面同意后才能把表交给修理铺"
    with round_settings(), round_transport(*replies, day=1, quality=level) as session:
        generate, args, _, requests, chunks = session
        set_feature(_FLAG, source != "disabled")
        set_feature("daily_listening_length", True)
        prior = dict(_days(1, {})[0], choice=choice)
        if source == "legacy":
            prior["legacy_story_continuation"] = prior["event_description"]
        state = args["player_state"]
        state["day_history"] = [prior] if source != "missing" else []
        state["daily_chapter_length"] = "standard" if source == "standard" else "listen"
        args["generation_tracker"] = GenerationCallTracker(resolve_daily_round_budget(state, level, "zh"))
        result = generate(**args)
    assert len(requests) == len(replies) and chunks == [result.event_description]
    system = [r["messages"][0]["content"] for r in requests]
    assert all(choice not in s for s in system)
    assert ("守住这条线的代价" in system[0]) == (source == "accepted")
    assert all("守住这条线的代价" not in s for s in system[1:])
    if source == "accepted":
        assert choice in requests[0]["messages"][1]["content"]


@pytest.mark.parametrize(("language", "ending", "basis", "pending"), [
    ("zh", "林岚猜船也许向东去了。渡口的人还没回信。", "主角确知", "正文没有证实"),
    ("en", "Lin suspected the boat went east. No reply had come.", "knows for certain", "unverified"),
])
def test_overnight_menu_separates_an_open_question_from_a_verified_fact(language, ending, basis, pending):
    state = dict(timeline=build_daily_timeline(start_date="2026-01-01", day_index=1), day_history=_days(1, {}))
    with round_settings():
        set_feature(_FLAG, True)
        menu = get_options_only_prompt(ending, state, {}, language)
        assert menu.index(ending) < menu.index(basis) < menu.index(pending)
        headers = json.loads(menu.splitlines()[-1])
        assert list(headers) == ["settled", "unconfirmed", "open", "options"]
        assert ("难以兼得" if language == "zh" else "in tension") in headers["open"]
        assert ("可以继续求证" if language == "zh" else "seek more information") in menu
        assert "unconfirmed" not in json.loads(get_options_only_prompt(ending, {}, {}, language).splitlines()[-1])
        set_feature(_FLAG, False)
        assert "unconfirmed" not in json.loads(get_options_only_prompt(ending, state, {}, language).splitlines()[-1])
