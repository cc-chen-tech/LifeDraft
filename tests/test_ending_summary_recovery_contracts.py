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
    from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state

    old = _state()
    old.round_history = [{"week": 0, "round": 0, "event_description": "开门。", "choice": "出门"}]
    old.decision_history = [{"week": 0, "round": 0, "choice": "出门"}]
    old.story_history = [{"week": 0, "round": 1, "story": "到达。", "choice": "进门"}]
    player = PlayerState.from_dict(migrate_legacy_state(old.to_dict()))
    player.day_history.append({"day_index": 27, "event_description": "回家。"})
    player.day_history.append({"day_index": 28, "event_description": "接信。", "choice": "回信"})
    player.timeline = build_daily_timeline(start_date=player.timeline["start_date"], day_index=29)
    generator = _RecordingGenerator()
    result = EndingEvaluator(generator).evaluate_ending(player, "zh")
    assert result["life_review"]["total_decisions"] == 3
    prompt = generator.calls[0]["prompt"]
    assert all(prompt.count(text) == 1 for text in ("开门。", "出门", "进门", "到达。", "接信。", "回信", "回家。"))


def test_complete_calendar_curves_apply_weekly_decay_forward_through_zero():
    from src.game.daily_timeline import build_daily_timeline

    state = PlayerState(
        mood=0, timeline=build_daily_timeline(start_date="2024-01-01", day_index=672),
        day_history=[
            {"day_index": day, "event_description": "他在等信。", "choice": "等待", "effects_applied": {}}
            for day in range(672)
        ],
    )
    data = EndingEvaluator().evaluate_ending(state, "zh")
    assert data["life_review"]["resource_curves"]["mood"] == [max(0, 60 - 2 * i) for i in range(97)]
    assert all(a["id"] != "enlightened" for a in data["achievements"]["list"])


def test_an_enriched_summary_cannot_change_or_invent_a_turning_point():
    state = PlayerState(day_history=[{
        "day_index": 0, "event_description": "他交还了城门钥匙。", "choice": "告别",
        "effects_applied": {"mood": 17}, "summary": "他拔出宝剑。",
    }])
    first = EndingEvaluator().evaluate_ending(state, "zh")
    state.day_history[0]["summary"] = "他接过印信。"
    second = EndingEvaluator().evaluate_ending(state, "zh")
    assert first == second
    assert first["life_review"]["key_turning_points"][0]["description"] == "他交还了城门钥匙。"


def test_english_long_ending_uses_english_parts_and_distinguishes_time_from_quantities():
    from src.game.daily_timeline import build_daily_timeline
    from src.services.life_summary_grounding import validated_summary
    from src.services.life_summary_parts import Evidence

    class Recorder:
        def __init__(self):
            self.calls = []

        def generate_completion(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["max_tokens"] == 4096:
                return "After 96 weeks, Lin carried the old letters home."
            return "Lin reread the letter."

    state = PlayerState(
        timeline=build_daily_timeline(start_date="2025-01-01", day_index=672),
        day_history=[
            {"day_index": day, "event_description": "Reading. " * 1500, "choice": "Wait"}
            for day in (0, 342, 671)
        ],
    )
    generator = Recorder()
    evaluator = EndingEvaluator(generator)
    data = evaluator.evaluate_ending(state, "en")
    assert evaluator.generated and data["summary"].startswith("After 96 weeks")
    assert len(generator.calls) == 4
    assert all(c.get("language") == "en" for c in generator.calls)
    part = Evidence(7, 8, "She chose to stay.", days=(42, 52))
    for claim in ("In week 7, Lin waited.", "On day 53, Lin stayed.", "She waited 11 days."):
        assert validated_summary(claim, part, language="en") == claim
    for claim in ("In week 1, Lin left.", "On day 54, Lin left.", "She waited 2 weeks.",
                  "In week 7, she read 7 books.", "She waited 11 days and bought 11 books."):
        assert validated_summary(claim, part, language="en") is None


def test_migrated_round_only_save_recovers_missing_summaries_and_choice_indexes():
    from src.game.daily_timeline import migrate_legacy_state

    old = PlayerState(week=96, round_history=[
        {"week": week, "round": turn, "choice": "出门", "choice_option_index": 0,
         "summary": f"遗存记录[{week}-{turn}]"}
        for week in range(96) for turn in range(3)
    ])
    state = PlayerState.from_dict(migrate_legacy_state(old.to_dict()))
    generator = _RecordingGenerator()
    data = EndingEvaluator(generator).evaluate_ending(state, "zh")
    assert data["life_review"]["total_decisions"] == 288
    assert all(a["id"] != "contrarian" for a in data["achievements"]["list"])
    assert generator.calls[0]["prompt"].count("遗存记录[") == 288


@pytest.mark.parametrize("year,expected", [(1998, True), (1999, False)])
def test_chinese_ending_can_reference_the_start_year_only(year, expected):
    class Recorder:
        def generate_completion(self, **kwargs):
            return f"{year}年，他离开小城。"

    evaluator = EndingEvaluator(Recorder())
    evaluator.evaluate_ending(_state(), "zh")
    assert evaluator.generated is expected


def test_legacy_day_without_choice_or_raw_story_retains_its_only_evidence():
    from src.game.daily_timeline import migrate_legacy_state
    from src.api.services.ending_review import ending_signature

    old = PlayerState(week=96, round_history=[
        {"week": 0, "round": 0, "summary": "他留在小城。"},
        {"week": 0, "round": 1, "event_description": "新的一天。", "summary": "覆盖失败。"},
    ])
    state = PlayerState.from_dict(migrate_legacy_state(old.to_dict()))
    signature = ending_signature(state, "zh")
    generator = _RecordingGenerator()
    EndingEvaluator(generator).evaluate_ending(state, "zh")
    prompt = generator.calls[0]["prompt"]
    assert prompt.count("他留在小城。") == 1
    assert prompt.count("新的一天。") == 1 and "覆盖失败。" not in prompt
    state.day_history[0]["summary"] = "他已离开。"
    assert ending_signature(state, "zh") != signature


@pytest.mark.parametrize("migrate", [True, False])
def test_end_of_week_replay_matches_actual_weekly_settlement_and_invalidates_changed_bonuses(migrate):
    from src.api.services.ending_review import ending_signature
    from src.game.daily_timeline import migrate_legacy_state
    from src.game.round.finalizer import RoundFinalizer

    state = PlayerState()
    finalizer = RoundFinalizer(lambda: state, None, lambda: "zh", None, None)
    finalizer.defer_post_week_enrichment = True
    finalizer.generate_weekly_summary = lambda: {
        "summary": "他向邻居借了一本书。", "bonus_effects": {"knowledge": 1}
    }
    expected = {key: [getattr(state, key)] for key in ("mood", "knowledge", "energy")}
    for week in range(96):
        for turn in range(3):
            state.round_history.append({
                "week": week, "round": turn, "choice": "借书", "choice_option_index": 0,
                "event_description": "他在看书。", "effects": {"energy": 1},
            })
            state.update(energy=1)
        finalizer.finalize_week({})
        for key in expected:
            expected[key].append(getattr(state, key))
    if migrate:
        state = PlayerState.from_dict(migrate_legacy_state(state.to_dict()))
        # Already migrated saves can still be missing these day-level indices.
        for day in state.day_history:
            day.pop("choice_option_index", None)
    signature = ending_signature(state, "zh")
    result = EndingEvaluator().evaluate_ending(state, "zh")
    assert result["life_review"]["resource_curves"] == expected
    assert result["life_review"]["total_decisions"] == 288
    assert not any(a["id"] == "contrarian" for a in result["achievements"]["list"])
    state.weekly_summaries[0]["summary"] = "改写的摘要"
    assert ending_signature(state, "zh") == signature
    state.weekly_summaries[0]["bonus_effects"] = {"knowledge": 2}
    assert ending_signature(state, "zh") != signature


def test_native_week_end_never_replays_a_superseded_weekly_bonus():
    from src.game.daily_timeline import build_daily_timeline

    state = PlayerState(
        mood=56, timeline=build_daily_timeline(start_date="2024-01-01", day_index=14),
        weekly_summaries=[{"week": 0, "bonus_effects": {"knowledge": 20}}],
        day_history=[
            {"day_index": day, "event_description": "仰望星空。", "choice": "向前。"}
            for day in range(14)
        ],
    )
    curves = EndingEvaluator().evaluate_ending(state, "zh")["life_review"]["resource_curves"]
    assert curves["mood"] == [60, 58, 56] and curves["knowledge"] == [50, 50, 50]


@pytest.mark.parametrize("field", ["weekly_summaries", "four_week_summaries", "yearly_summaries"])
def test_only_surviving_archive_drives_ending_and_resource_endpoint(field):
    from src.api.services.ending_review import ending_signature

    state = PlayerState(week=96, energy=19, mood=21, knowledge=89)
    setattr(state, field, [{"week": 0, "summary": "他在档案室找到了信。"}])
    original = ending_signature(state, "zh")
    generator = _RecordingGenerator()
    result = EndingEvaluator(generator).evaluate_ending(state, "zh")
    assert len(generator.calls) == 1
    assert generator.calls[0]["prompt"].count("他在档案室找到了信。") == 1
    for key, values in result["life_review"]["resource_curves"].items():
        assert len(values) == 97 and values[-1] == result["final_stats"][key]
    getattr(state, field)[0]["summary"] = "他又打开抽屉。"
    assert ending_signature(state, "zh") != original


def test_old_periods_are_only_a_fallback_and_unused_archives_do_not_expire_a_review():
    from src.api.services.ending_review import ending_signature

    state = PlayerState(
        week=96,
        weekly_summaries=[{"week": 0, "summary": "他在档案室找到了信。"}],
        yearly_summaries=[{"summary": "他从未见过信。"}],
    )
    original = ending_signature(state, "zh")
    state.yearly_summaries[0]["summary"] = "他离开了。"
    assert ending_signature(state, "zh") == original
    generator = _RecordingGenerator()
    EndingEvaluator(generator).evaluate_ending(state, "zh")
    prompt = generator.calls[0]["prompt"]
    assert "他在档案室找到了信。" in prompt and "他离开了。" not in prompt


@pytest.mark.parametrize("migrate", [False, True])
@pytest.mark.parametrize("low", [True, False])
def test_phoenix_uses_real_round_and_weekly_energy_with_clamping(migrate, low):
    from src.game.daily_timeline import migrate_legacy_state

    state = PlayerState(
        week=96, energy=100,
        weekly_summaries=[{"week": i, "summary": "继续向前。", "bonus_effects": {"energy": 1}}
                          for i in range(96)],
        round_history=[
            {"week": week, "round": turn, "event_description": "穿过山口。", "choice": "继续",
             "effects": {"energy": (-60 if low else -40) if week == turn == 0 else 0}}
            for week in range(96) for turn in range(3)
        ],
    )
    if migrate:
        state = PlayerState.from_dict(migrate_legacy_state(state.to_dict()))
    result = EndingEvaluator().evaluate_ending(state, "zh")
    assert result["life_review"]["resource_curves"]["energy"][1] == (11 if low else 31)
    assert any(a["id"] == "phoenix" for a in result["achievements"]["list"]) == low


def test_phoenix_notices_a_brief_dip_before_the_end_of_the_week():
    state = PlayerState(
        energy=82, day_history=[
            {"day_index": index, "choice": "前行。", "effects_applied": {"energy": effect}}
            for index, effect in enumerate([-41, 53])
        ],
    )
    result = EndingEvaluator().evaluate_ending(state, "zh")
    assert result["life_review"]["resource_curves"]["energy"] == [70, 82]
    assert any(a["id"] == "phoenix" for a in result["achievements"]["list"])
