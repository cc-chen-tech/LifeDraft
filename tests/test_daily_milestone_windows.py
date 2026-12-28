"""A delayed worker must summarize the accepted period, not the newest days."""

import pytest

from config.prompts import get_four_week_summary_prompt, get_yearly_summary_prompt
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState

pytestmark = pytest.mark.unit


class _Summaries:
    def __init__(self):
        self.prompts = []

    def generate_four_week_summary(self, *args, **kwargs):
        self.prompts.append(get_four_week_summary_prompt(*args, **kwargs))
        return "four weeks"

    def generate_yearly_summary(self, *args, **kwargs):
        self.prompts.append(get_yearly_summary_prompt(*args, **kwargs))
        return "year"


def _loop(days, language):
    loop = object.__new__(GameLoop)
    loop.language = language
    loop.ai_generator = _Summaries()
    loop.player_state = PlayerState(
        timeline=build_daily_timeline(start_date="2025-01-01", day_index=days),
        timeline_version=2,
        day_history=[
            {
                "event_id": f"day-{i}",
                "day_index": i,
                "story_date": build_daily_timeline(start_date="2025-01-01", day_index=i)[
                    "current_date"
                ],
                "event_description": f"story[{i+1}]",
                "choice": f"choice[{i+1}]",
            }
            for i in range(days)
        ],
    )
    return loop


@pytest.mark.parametrize("language", ["zh", "en"])
def test_late_four_week_retry_uses_dates_and_preserves_newest_summary(language):
    loop = _loop(86, language)
    state = loop.player_state
    state.four_week_summaries = [
        {"end_week": 3, "summary": "legacy"},
        {"timeline_version": 2, "start_day": 56, "end_day": 83, "summary": "newer"},
    ]
    record = state.day_history[55]
    record["summary_milestones"] = ["long_term"]
    # A migrated history need not have a record for every calendar day.
    del state.day_history[32]
    for _ in range(2):
        loop._generate_daily_milestone_summaries(record)

    (prompt,) = loop.ai_generator.prompts
    assert "story[29]" in prompt and "choice[56]" in prompt
    assert "2025-01-29" in prompt and "2025-02-25" in prompt
    assert "story[28]" not in prompt and "choice[57]" not in prompt
    assert "第27周" not in prompt and "Week 0" not in prompt
    legacy, saved, newest = state.four_week_summaries
    assert (saved["start_day"], saved["end_day"]) == (28, 55)
    assert legacy["summary"] == "legacy" and newest["summary"] == "newer"


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("has_periods", [False, True])
def test_yearly_retry_excludes_future_periods_and_includes_last_day(language, has_periods):
    loop = _loop(395, language)
    state = loop.player_state
    if has_periods:
        state.four_week_summaries = [
            {
                "timeline_version": 2,
                "start_day": end - 27,
                "end_day": end,
                "summary": f"period[{end + 1}]",
            }
            for end in range(27, 393, 28)
        ]
    record = state.day_history[364]
    record["summary_milestones"] = ["yearly"]
    for _ in range(2):
        loop._generate_daily_milestone_summaries(record)

    (prompt,) = loop.ai_generator.prompts
    if has_periods:
        assert "period[364]" in prompt and "story[364]" not in prompt
    else:
        assert "story[1]" in prompt and "story[364]" in prompt
    assert "period[392]" not in prompt and "story[366]" not in prompt
    assert "story[365]" in prompt and "2025-12-31" in prompt
    assert "48周" not in prompt and "48 weeks" not in prompt
    (saved,) = state.yearly_summaries
    assert (saved["start_day"], saved["end_day"]) == (0, 364)


def test_yearly_review_fills_missing_period_without_repeating_existing_days():
    loop = _loop(365, "zh")
    state = loop.player_state
    record = state.day_history[-1]
    record["summary_milestones"] = ["yearly"]
    period = {"start_day": 28, "end_day": 55, "summary": "existing"}
    state.four_week_summaries = [period, period.copy(), {"end_week": 47}]

    loop._generate_daily_milestone_summaries(record)

    (prompt,) = loop.ai_generator.prompts
    assert prompt.count("existing") == 1
    assert prompt.index("story[28]") < prompt.index("existing") < prompt.index("story[57]")
    assert "story[29]" not in prompt and "story[56]" not in prompt


def test_reloading_another_save_during_summary_discards_the_old_result():
    loop = _loop(28, "zh")
    original = loop.player_state
    record = original.day_history[-1]
    record["summary_milestones"] = ["long_term"]

    def reload_during_generation(*args, **kwargs):
        loop.player_state = original.model_copy(deep=True)
        return "stale"

    loop.ai_generator.generate_four_week_summary = reload_during_generation
    loop._generate_daily_milestone_summaries(record)

    assert loop.player_state is not original
    assert original.four_week_summaries == loop.player_state.four_week_summaries == []


def test_old_milestone_cannot_start_after_switching_saves():
    loop = _loop(28, "zh")
    original = loop.player_state
    record = original.day_history[-1]
    record["summary_milestones"] = ["long_term"]
    loop.player_state = original.model_copy(deep=True)
    loop._generate_daily_milestone_summaries(record, source_state=original)
    assert not loop.ai_generator.prompts
    assert not loop.player_state.four_week_summaries


@pytest.mark.parametrize("language", ["zh", "en"])
def test_annual_summary_includes_original_and_choice_for_uncovered_days(language):
    loop = _loop(365, language)
    state = loop.player_state
    state.four_week_summaries = [
        {"timeline_version": 2, "start_day": 0, "end_day": 27, "summary": "这4周平静地度过了。"},
        {
            "timeline_version": 2,
            "start_day": 28,
            "end_day": 55,
            "summary": "完整记录仍保存在事件账本中。",
        },
        {"timeline_version": 2, "start_day": 56, "end_day": 83, "summary": "账户余额为50000元。"},
        {"timeline_version": 2, "start_day": 84, "end_day": 363, "summary": "bad-window"},
    ]
    state.day_history[-1].update(summary="compressed", summary_milestones=["yearly"])
    assert loop._generate_daily_milestone_summaries(state.day_history[-1])
    (prompt,) = loop.ai_generator.prompts
    for i in range(1, 366):
        assert prompt.count(f"story[{i}]") == prompt.count(f"choice[{i}]") == 1
    assert all(row["summary"] not in prompt for row in state.four_week_summaries)


@pytest.mark.parametrize("period", ["long_term", "yearly"])
def test_failed_milestone_can_resume_without_reapplying_world_changes(period):
    from src.ai.daily_scene import pending_causes
    from src.game.world_constraint_freshness import derive_legacy_freshness

    days = 28 if period == "long_term" else 365
    loop = _loop(days, "zh")
    state = loop.player_state
    record = state.day_history[-1]
    record.update(
        summary_milestones=[period],
        postprocessing_status="pending",
        postprocessing={"entities_materialized": {}, "world": {}, "narrative": {}},
    )
    record["postprocessing"]["narrative"] = {"narrative_memory": {"consequences": [
        {"status": "pending", "cause": "带走书", "possible_effect": "未能及时归还"}
    ]}}
    persisted = []
    loop._daily_postprocess_persist_callback = lambda: persisted.append(record["postprocessing_status"]) or True
    name = "generate_four_week_summary" if days == 28 else "generate_yearly_summary"
    placeholder = "这4周平静地度过了。" if days == 28 else "这一年充满了各种经历。"
    attempts = iter((placeholder, "故事主线得以延续。"))
    def generate(*args, **kwargs):
        assert persisted and persisted[0] == "complete"
        return next(attempts)

    setattr(loop.ai_generator, name, generate)
    loop._process_daily_record(record["event_id"])
    assert record["postprocessing_status"] == "complete"
    assert pending_causes(state.day_history) == ["带走书"]
    assert derive_legacy_freshness(state.day_history) == derive_legacy_freshness([])
    assert not state.four_week_summaries and not state.yearly_summaries
    loop._queue_daily_postprocessing = loop._process_daily_record
    loop._retry_pending_daily_postprocessing()
    assert record["postprocessing_status"] == "complete"
    (saved,) = state.four_week_summaries + state.yearly_summaries
    assert saved["summary"] == "故事主线得以延续。"


def test_loading_a_previous_completed_placeholder_only_repairs_its_summary():
    loop = _loop(28, "zh")
    record = loop.player_state.day_history[-1]
    record.update(summary_milestones=["long_term"], postprocessing_status="complete")
    loop.player_state.four_week_summaries = [
        {"timeline_version": 2, "start_day": 0, "end_day": 27, "summary": "这4周平静地度过了。"}
    ]
    loop._daily_postprocess_persist_callback = lambda: True
    loop._queue_daily_postprocessing = loop._process_daily_record
    loop._retry_pending_daily_postprocessing()
    loop._retry_pending_daily_postprocessing()
    assert len(loop.ai_generator.prompts) == 1
    (saved,) = loop.player_state.four_week_summaries
    assert saved["summary"] == "four weeks"
    assert record["postprocessing_status"] == "complete"
    assert "postprocessing" not in record


@pytest.mark.parametrize("milestone,days", [("long_term", 28), ("yearly", 365)])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_period_uses_continuations_and_transitions_and_rejects_rewrite(milestone, days, language):
    loop = _loop(days, language)
    state = loop.player_state
    record = state.day_history[-1]
    record.update(
        summary_milestones=[milestone], story_continuation="after the gate",
        transition_text="the keeper left",
    )
    original = loop.ai_generator.prompts
    method = "generate_yearly_summary" if days == 365 else "generate_four_week_summary"
    generate = getattr(loop.ai_generator, method)

    def changed(*args, **kwargs):
        result = generate(*args, **kwargs)
        record["transition_text"] = "the keeper stayed"
        return result

    setattr(loop.ai_generator, method, changed)
    saved = loop._generate_daily_milestone_summaries(record)
    assert "after the gate" in original[0] and "the keeper left" in original[0]
    assert not saved and not state.four_week_summaries and not state.yearly_summaries
    assert loop._generate_daily_milestone_summaries(record)
    assert "the keeper stayed" in original[-1] and "the keeper left" not in original[-1]


def test_uncovered_day_with_only_a_synopsis_cannot_be_changed_during_generation():
    loop = _loop(365, "zh")
    state = loop.player_state
    record = state.day_history[-1]
    record["summary_milestones"] = ["yearly"]
    first = state.day_history[0]
    first.update(event_description="", summary="守门员离开了。")
    generate = loop.ai_generator.generate_yearly_summary

    def changed(*args, **kwargs):
        result = generate(*args, **kwargs)
        first["summary"] = "守门员留下了。"
        return result

    loop.ai_generator.generate_yearly_summary = changed
    assert not loop._generate_daily_milestone_summaries(record)
    assert "守门员离开了" in loop.ai_generator.prompts[0]
    assert not state.yearly_summaries


def test_legacy_period_can_never_reintroduce_weekly_placeholders():
    from src.game.period_summaries import summary_text

    periods = [{"week": 0, "summary": "本周平静地度过了。"}, {"week": 1, "summary": "N/A"}]
    row = {
        "summaries": periods,
        "combined_summary": "\n\n".join(f"Week {s['week']}: {s['summary']}" for s in periods),
    }
    assert not summary_text(row)
    periods.append({"week": 2, "summary": "修补城门。"})
    assert summary_text(row) == "修补城门。"


@pytest.mark.parametrize("entry", [
    {"start_day": 0, "end_day": 27}, {"timeline_version": 2, "end_day": 27},
])
def test_daily_recovery_and_yearly_summary_agree_on_legacy_periods(entry):
    loop = _loop(365, "en")
    state = loop.player_state
    state.four_week_summaries = [dict(entry, summary="Stored weeks.")]
    monthly, yearly = state.day_history[27], state.day_history[-1]
    monthly["summary_milestones"] = ["long_term"]
    yearly["summary_milestones"] = ["yearly"]
    assert loop._generate_daily_milestone_summaries(monthly)
    assert loop._generate_daily_milestone_summaries(yearly)
    (prompt,) = loop.ai_generator.prompts
    assert prompt.count("Stored weeks.") == 1 and "story[1]" not in prompt
    assert len(state.four_week_summaries) == 1


def test_slow_period_does_not_block_later_world_extraction():
    from threading import Event

    loop = GameLoop(language="zh", ai_generator=_Summaries())
    state = loop.player_state = _loop(29, "zh").player_state
    state.day_history[27].update(summary_milestones=["long_term"], postprocessing_status="complete")
    state.day_history[28].update(postprocessing_status="pending")
    started, release, following, completed = Event(), Event(), Event(), Event()

    def generate(*args, **kwargs):
        started.set()
        release.wait(5)
        return "守门员入城。"

    def extract(*args, **kwargs):
        following.set()
        return {"summary": "城市苏醒。"}, {}, {}

    def persist():
        if state.four_week_summaries:
            completed.set()
        return True

    loop.ai_generator.generate_four_week_summary = generate
    loop._extract_daily_enrichment = extract
    loop._daily_postprocess_persist_callback = persist
    try:
        loop._queue_daily_postprocessing("day-27")
        assert started.wait(2)
        loop._queue_daily_postprocessing("day-28")
        assert following.wait(2)
        release.set()
        assert completed.wait(2)
    finally:
        release.set()
        loop.shutdown()


def test_period_completes_sparse_migrated_evidence_without_repeating_the_mirror():
    from src.game.daily_timeline import migrate_legacy_state

    loop = _loop(28, "zh")
    state = loop.player_state
    state.round_history = [{"week": 0, "round": 0, "event_description": "林岚登上城墙。"}]
    state.story_history = [
        {"week": 0, "round": 0, "story": "林岚登上城墙。", "continuation": "城门还开着。", "choice": "继续守门"},
        {"week": 0, "round": 1, "story": "她收到飞鸽传书。", "choice": "展开信纸"},
    ]
    last = state.day_history[-1]
    last["summary_milestones"] = ["long_term"]
    state.day_history = migrate_legacy_state({"round_history": state.round_history})["day_history"] + [last]
    assert loop._generate_daily_milestone_summaries(last)
    (prompt,) = loop.ai_generator.prompts
    for item in ("林岚登上城墙。", "城门还开着。", "继续守门", "她收到飞鸽传书。", "展开信纸", "story[28]"):
        assert prompt.count(item) == 1


@pytest.mark.parametrize("unsettled", ["superseded", "future"])
def test_unsettled_milestone_neither_schedules_nor_generates_a_summary(unsettled):
    from src.game.period_summaries import needs_period_repair

    loop = _loop(28, "zh")
    state = loop.player_state
    last = state.day_history[-1]
    last["summary_milestones"] = ["long_term"]
    if unsettled == "future":
        state.timeline = build_daily_timeline(start_date="2025-01-01", day_index=27)
    else:
        last["status"] = "superseded"
    assert not needs_period_repair(state, last)
    assert not loop._generate_daily_milestone_summaries(last)
    assert not loop.ai_generator.prompts and not state.four_week_summaries


def test_legacy_summary_inputs_keep_full_text_before_the_clipped_event():
    from src.game.period_summaries import decision_material

    assert decision_material([{
        "story_text": "她打开信封，见到久违的笔迹。", "event": "她打开信封",
        "choice_text": "回信。", "continuation": "她取来信纸。",
    }], "zh") == ["她打开信封，见到久违的笔迹。\n她取来信纸。\n选择: 回信。"]


@pytest.mark.parametrize(("length", "milestone"), [(28, "long_term"), (365, "yearly")])
def test_legacy_rounds_without_turn_numbers_do_not_overwrite_each_other(length, milestone):
    from src.game.daily_timeline import migrate_legacy_state
    from src.services.life_history import life_history

    loop = _loop(length, "zh")
    state = loop.player_state
    state.round_history = [
        {"week": 0, "event_description": "她登上城楼。", "choice": "守门。"},
        {"week": 0, "event_description": "她看见一骑飞驰。", "choice": "取信。"},
    ]
    last = state.day_history[-1]
    last["summary_milestones"] = [milestone]
    state.day_history = migrate_legacy_state({"round_history": state.round_history})["day_history"] + [last]
    assert len(life_history(state)) == 3
    assert loop._generate_daily_milestone_summaries(last)
    (prompt,) = loop.ai_generator.prompts
    for text in ("她登上城楼。", "守门。", "她看见一骑飞驰。", "取信。"):
        assert prompt.count(text) == 1
