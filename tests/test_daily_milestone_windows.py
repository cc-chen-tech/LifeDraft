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
