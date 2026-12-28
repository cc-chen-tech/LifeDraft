from __future__ import annotations

from typing import Any

from src.game.game_loop import GameLoop
from src.game.state import PlayerState
import pytest

pytestmark = [pytest.mark.unit]


class _PeriodicSummaryProvider:
    def __init__(self):
        self.four_week_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.yearly_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def generate_four_week_summary(self, *args: Any, **kwargs: Any) -> str:
        self.four_week_calls.append((args, kwargs))
        return "Four-week review"

    def generate_yearly_summary(self, *args: Any, **kwargs: Any) -> str:
        self.yearly_calls.append((args, kwargs))
        return "Yearly review"


class _UserSummaryGenerator:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    def generate_summary(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"summary_text": "Player review", "decisions_count": len(kwargs["decisions"])}


def _loop(language: str = "zh", provider: _PeriodicSummaryProvider | None = None) -> GameLoop:
    return GameLoop(language=language, ai_generator=provider or _PeriodicSummaryProvider())


def test_fallback_events_preserve_localized_era_round_and_resource_contracts() -> None:
    loop = _loop()
    loop.player_state = PlayerState(
        week=6,
        current_round=1,
        character_settings={"era": {"era_description": "未来城市"}},
    )

    weekly = loop._generate_fallback_event()
    round_event = loop._generate_fallback_event(is_round=True)

    assert "未来城市" in weekly.event_description
    assert [option.effects for option in weekly.options] == [
        {"energy": 5, "mood": 5, "knowledge": 0},
        {"energy": -5, "mood": 0, "knowledge": 5},
    ]
    assert "平静的一天" in round_event.event_description
    assert round_event.options[0].effects["energy"] == 0
    assert round_event.options[0].text == "继续保持现有节奏"


def test_english_fallback_and_progress_work_without_generation() -> None:
    loop = _loop(language="en")

    event = loop._generate_fallback_event()

    assert event.event_description.startswith("You had a quiet week.")
    assert [option.text for option in event.options] == [
        "Keep status quo and move forward",
        "Reflect on life direction",
    ]
    assert loop.get_progress() == {}
    assert loop.is_game_over() is False

    loop.player_state = PlayerState(week=24, age=26)
    progress = loop.get_progress()

    assert loop.get_state() is loop.player_state
    assert progress["week"] == 24
    assert progress["age"] == 26
    assert progress["progress_percent"] > 0


def test_periodic_summaries_store_bounded_history_and_provider_context() -> None:
    provider = _PeriodicSummaryProvider()
    loop = _loop(provider=provider)
    loop.player_state = PlayerState(
        week=48,
        character_settings={"occupation": "architect"},
        story_history=[
            {"week": 3, "story": "outside window"},
            {"week": 4, "story": "first eligible"},
            {"week": 7, "story": "last eligible"},
            {"week": 8, "story": "next period"},
        ],
        decision_history=[
            {"week": 4, "choice": "start"},
            {"week": 7, "choice": "finish"},
            {"week": 8, "choice": "later"},
        ],
        four_week_summaries=[
            {"start_week": 0, "summary": "first block"},
            {"start_week": 4, "summary": "second block"},
            {"start_week": 48, "summary": "future block"},
        ],
    )

    loop._generate_four_week_summary(8)
    loop._generate_yearly_summary(48)

    four_week_args, four_week_kwargs = provider.four_week_calls[0]
    assert four_week_args[0] == ["first eligible", "last eligible"]
    assert [decision["choice"] for decision in four_week_args[1]] == ["start", "finish"]
    assert four_week_args[2:] == (loop.player_state.character_settings, "zh")
    assert four_week_kwargs["game_date_info"] == loop.player_state.get_game_date_info()
    assert loop.player_state.four_week_summaries[-1] == {
        "start_week": 4,
        "end_week": 7,
        "summary": "Four-week review",
        "date_info": loop.player_state.get_game_date_info(),
    }

    yearly_args, yearly_kwargs = provider.yearly_calls[0]
    assert yearly_args[0] == [
        {"start_week": 0, "summary": "first block"},
        {"start_week": 4, "summary": "second block"},
        loop.player_state.four_week_summaries[-1],
    ]
    assert yearly_args[1:] == (loop.player_state.character_settings, 0, 47, "zh")
    assert yearly_kwargs["game_date_info"] == loop.player_state.get_game_date_info()
    assert loop.player_state.yearly_summaries[-1]["summary"] == "Yearly review"
    assert loop.player_state.yearly_summaries[-1]["end_week"] == 47


def test_user_summary_handles_empty_history_and_delegates_bounded_decisions() -> None:
    loop = _loop(language="en")
    loop.player_state = PlayerState(week=7, decision_history=[])

    assert loop.generate_summary(3) == {
        "start_week": 5,
        "end_week": 7,
        "summary": "No decisions made during this period.",
        "highlights": [],
    }

    loop.player_state.decision_history = [
        {"week": 1, "choice": "outside period"},
        {"week": 3, "choice": "first sparse week"},
        {"week": 5, "choice": "inside period"},
        {"week": 7, "choice": "current week"},
    ]
    summary_generator = _UserSummaryGenerator()
    loop.yearly_summary_gen = summary_generator

    result = loop.generate_summary(3)

    assert result == {"summary_text": "Player review", "decisions_count": 3}
    assert summary_generator.calls[0]["start_week"] == 3
    assert summary_generator.calls[0]["end_week"] == 7
    assert [item["choice"] for item in summary_generator.calls[0]["decisions"]] == [
        "first sparse week",
        "inside period",
        "current week",
    ]
    assert summary_generator.calls[0]["end_state"] is loop.player_state
    assert summary_generator.calls[0]["language"] == "en"


def test_user_summary_respects_one_inclusive_week_and_includes_daily_story_and_choice():
    from src.game.daily_timeline import build_daily_timeline

    loop = _loop()
    loop.player_state = PlayerState(
        week=0,
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=15),
        day_history=[
            {"day_index": 13, "event_description": "早期记录", "choice": "等待"},
            {"day_index": 14, "event_description": "抵达书店", "choice": "买书"},
        ],
    )
    loop.yearly_summary_gen = _UserSummaryGenerator()
    result = loop.generate_summary(1)
    assert result["decisions_count"] == 1
    (call,) = loop.yearly_summary_gen.calls
    assert call["start_week"] == call["end_week"] == 2
    assert call["decisions"][0]["event"] == "抵达书店"
    assert call["decisions"][0]["choice"] == "买书"


def test_compatibility_summary_does_not_relabel_short_history_as_an_entire_year():
    class Client:
        def __init__(self):
            self.calls = []

        def generate_completion(self, **kwargs):
            self.calls.append(kwargs["prompt"])
            return "从求学到毕业，她读完了所有书。"

    provider = Client()
    loop = GameLoop(language="zh", ai_generator=provider)
    loop.player_state = PlayerState(
        week=2,
        day_history=[
            {"day_index": day, "event_description": f"原文[{day}]", "choice": f"选择[{day}]",
             "transition_text": f"转场[{day}]"}
            for day in range(16)
        ],
    )
    assert loop.generate_summary(3)["decisions_count"] == 16
    (prompt,) = provider.calls
    assert "第1年" not in prompt and "第1-3周" in prompt
    for day in range(16):
        assert prompt.count(f"原文[{day}]") == prompt.count(f"选择[{day}]") == 1
        assert prompt.count(f"转场[{day}]") == 1


def test_legacy_four_week_generation_reads_the_same_complete_rounds_as_manual_review():
    provider = _PeriodicSummaryProvider()
    loop = _loop(provider=provider)
    loop.player_state = PlayerState(
        week=4,
        round_history=[{"week": 1, "story_text": "林岚重返旧城。", "choice_text": "开门"}],
        story_history=[{"week": 2, "story_text": "她回到书店。", "continuation": "门开了。"}],
        decision_history=[{"week": 1, "event": "林岚重返..."}],
    )
    loop._generate_four_week_summary(4)
    args, _ = provider.four_week_calls[0]
    assert args[0] == ["林岚重返旧城。", "她回到书店。\n门开了。"]
    assert args[1][0]["choice"] == "开门"


def test_legacy_year_uses_nested_four_week_archives_and_ignores_undated_rows():
    provider = _PeriodicSummaryProvider()
    loop = _loop(provider=provider)
    loop.player_state = PlayerState(
        week=48,
        four_week_summaries=[
            "没有日期的旧记录。",
            {"week": 4, "summaries": [{"week": 0, "summary": "林岚回城。"}]},
            {"start_week": 4, "summary": "她打开书店。"},
            {"week": 52, "combined_summary": "下一年。"},
        ],
    )
    loop._generate_yearly_summary(48)
    args, _ = provider.yearly_calls[0]
    assert [row["summary"] for row in args[0]] == ["林岚回城。", "她打开书店。"]
