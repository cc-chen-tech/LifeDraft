"""Provider-free recovery contracts for final life summaries."""

from typing import Any

from src.game.endings import EndingEvaluator
from src.game.state import PlayerState
import pytest

pytestmark = [pytest.mark.unit]



class _RecordingGenerator:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def generate_completion(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "Lin built a careful life through patient choices."


class _FailingGenerator:
    def generate_completion(self, **_kwargs: Any) -> str:
        raise RuntimeError("provider unavailable")


def _state() -> PlayerState:
    return PlayerState(
        player_name="Lin",
        age=34,
        week=72,
        energy=66,
        mood=71,
        knowledge=79,
        wealth=24000,
        character_settings={
            "era": {"year": 1998},
            "age": {"age": 22},
            "gender": {"gender": "nonbinary"},
            "traits": {"personality": "observant"},
        },
        decision_history=[{"choice": "Stayed with the community archive"}],
        four_week_summaries=[{"summary": "Built trust with neighbors."}],
    )


def test_generated_ending_summary_receives_life_context() -> None:
    generator = _RecordingGenerator()

    summary = EndingEvaluator(generator)._generate_summary(_state(), "balanced", "en")

    assert summary == "Lin built a careful life through patient choices."
    assert len(generator.calls) == 1
    prompt = str(generator.calls[0]["prompt"])
    assert "Started at age 22" in prompt
    assert "Stayed with the community archive" in prompt
    assert "Built trust with neighbors." in prompt
    assert generator.calls[0]["max_tokens"] == 4096


def test_failing_ending_summary_generator_returns_localized_template() -> None:
    state = _state()

    summary = EndingEvaluator(_FailingGenerator())._generate_summary(state, "scholar", "zh")

    assert "学术" in summary
    assert str(state.knowledge) in summary


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_daily_final_review_uses_all_choices_history_and_actual_week_without_mutating_save(lang):
    from src.game.daily_timeline import build_daily_timeline

    state = PlayerState(
        energy=86, mood=42, knowledge=60, week=0,
        timeline_version=2, timeline=build_daily_timeline(start_date="2025-01-01", day_index=672),
        day_history=[
            {
                "day_index": day, "event_description": f"story[{day}]",
                "story_continuation": f"continuation[{day}]", "choice": f"steady 稳妥[{day}]",
                "choice_option_index": 0 if day == 0 else 1, "transition_text": f"link[{day}]",
                "effects_applied": {"energy": 16} if day in (0, 671) else {"energy": 0},
                "summary": None,
            } for day in reversed([*range(30), 671])
        ],
    )
    original = state.model_dump()
    generator = _RecordingGenerator()
    data = EndingEvaluator(generator).evaluate_ending(state, lang)
    assert state.model_dump() == original
    (call,) = generator.calls
    prompt = call["prompt"]
    assert ("96周" if lang == "zh" else "96 weeks") in prompt
    assert prompt.index("story[0]") < prompt.index("story[15]") < prompt.index("story[671]")
    for day in [*range(30), 671]:
        for marker in ("story", "continuation", "稳妥", "link"):
            assert prompt.count(f"{marker}[{day}]") == 1
    review = data["life_review"]
    assert review["total_decisions"] == 31
    assert review["favorite_choice_type"] == ("稳健" if lang == "zh" else "Steady")
    assert [point["week"] for point in review["key_turning_points"]] == [1, 96]
    for key in ("energy", "mood", "knowledge"):
        assert len(review["resource_curves"][key]) == 97
        assert review["resource_curves"][key][-1] == data["final_stats"][key]
    badges = {item["id"]: item for item in data["achievements"]["list"]}
    assert badges["decisive"]["unlocked_at_week"] == 96
    assert "contrarian" not in badges and "phoenix" not in badges


def test_legacy_ending_includes_early_decisions_and_nested_summary_only_history():
    player = _state()
    player.decision_history = [{"week": i, "choice": f"decision[{i}]"} for i in range(15)]
    player.four_week_summaries = [
        {"week": 4 * i, "summaries": [{"summary": f"period[{i}]"}]} for i in range(12)
    ]
    generator = _RecordingGenerator()
    EndingEvaluator(generator).evaluate_ending(player, "en")
    prompt = generator.calls[0]["prompt"]
    for i in range(15):
        assert f"decision[{i}]" in prompt
    for i in range(12):
        assert f"period[{i}]" in prompt


@pytest.mark.parametrize("answer", [" ", "抱歉，我无法生成总结。", "她的账户余额为5000元。", '{"foo": "bar"}'])
def test_non_answers_cannot_be_served_as_ending_stories(answer):
    class Invalid:
        def generate_completion(self, **kwargs):
            return answer

    result = EndingEvaluator(Invalid()).evaluate_ending(_state(), "zh")
    assert result["summary"].strip() and answer.strip() != result["summary"].strip()
    assert "5000" not in result["summary"]


def test_migrated_story_turns_are_counted_once_and_only_actual_decisions_count():
    from src.game.daily_timeline import migrate_legacy_state

    old = _state()
    old.round_history = [{"week": 0, "round": 0, "event_description": "开门。", "choice": "出门"}]
    old.decision_history = [{"week": 0, "round": 0, "choice": "出门"}]
    old.story_history = [{"week": 0, "round": 1, "story": "到达。", "choice": "进门"}]
    player = PlayerState.from_dict(migrate_legacy_state(old.to_dict()))
    player.day_history.append({"day_index": 27, "event_description": "回家。"})
    player.day_history.append({"day_index": 28, "event_description": "接信。", "choice": "回信"})
    generator = _RecordingGenerator()
    result = EndingEvaluator(generator).evaluate_ending(player, "zh")
    assert result["life_review"]["total_decisions"] == 3
    prompt = generator.calls[0]["prompt"]
    assert all(prompt.count(text) == 1 for text in ("开门。", "出门", "进门", "到达。", "接信。", "回信", "回家。"))
