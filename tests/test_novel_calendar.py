"""Daily narrative time follows the event date, including delayed projection replay."""

import random
from types import SimpleNamespace

import pytest

from config.feature_flags import reset_features, set_feature
from src.game.continuity_ledger import ContinuityLedger
from src.game.daily_timeline import build_daily_timeline, narrative_week
from src.game.narrative_manager import NarrativeManager
from src.game.state.player_state import PlayerState
from src.game.world_projection_resolver import resolve_world_context
from src.game.world_projection_state import apply_world_projection_patch

pytestmark = [pytest.mark.unit]


def test_narrative_week_uses_authoritative_day_not_display_or_legacy_counters():
    state = PlayerState(
        week=0, timeline=build_daily_timeline(start_date="2025-12-25", day_index=63)
    )
    state.timeline["week_number"] = 1
    assert narrative_week(state) == narrative_week(state.to_dict()) == 9
    assert narrative_week({"week": 13}) == 13
    assert narrative_week(PlayerState(week=7)) == 7
    NarrativeManager.process_foreshadowing_seeds(state, [{"description": "钥匙上有一圈绿胶布"}])
    assert state.foreshadowing_seeds[0]["planted_week"] == 9
    assert state.week == 0


def test_delayed_seed_uses_source_week_and_survives_save():
    state = PlayerState(timeline=build_daily_timeline(start_date="2025-12-25", day_index=63))
    state.world_projection_state["applied_through_day_index"] = 6
    projection = dict(
        event_id="day-7",
        revision=1,
        day_index=7,
        source_hash="day-seven",
        status="ready",
        option_patches_json={"0": {}},
        story_patch_json={"foreshadowing_seeds": [{"description": "钥匙上有一圈绿胶布"}]},
    )
    assert apply_world_projection_patch(state, projection, 0)
    state = PlayerState.from_dict(state.to_dict())
    assert not apply_world_projection_patch(state, projection, 0)
    seeds = state.world_projection_state["world"]["foreshadowing_seeds"]
    assert len(seeds) == 1
    assert seeds[0]["planted_week"] == 1


def test_daily_ledger_date_uses_story_date():
    ledger = ContinuityLedger.from_player_state(PlayerState())
    ledger.record_committed_event(
        event_id="day-7",
        week=1,
        round_number=0,
        date_info={"story_date": "2026-01-01", "day_index": 7},
        summary="归来",
        story_text="归来",
        choice="进门",
        fact_updates=[],
    )
    rendered = ledger.build_constraints_text()
    assert "2026-01-01" in rendered
    assert "年月第周" not in rendered


def test_day_64_mature_projection_seed_activates_once_without_speculative_mutation():
    state = PlayerState(timeline=build_daily_timeline(start_date="2026-01-01", day_index=63))
    state.world_projection_state["world"]["foreshadowing_seeds"] = [
        {
            "description": "绿胶布",
            "planted_week": 0,
            "maturity_weeks": 8,
            "source": {"event_id": "day-0", "day_index": 0, "revision": 1},
        }
    ]
    before = random.getstate()
    set_feature("daily_world_projection_v1", True)
    try:
        candidate = state.model_copy(deep=True)
        model = resolve_world_context(candidate).hard_world_model
        assert model.current_week == 9
        projected = SimpleNamespace(
            week=narrative_week(candidate),
            foreshadowing_seeds=model.hard_foreshadowing_seeds,
            pending_storylines=candidate.pending_storylines,
            foreshadowing_metrics=candidate.foreshadowing_metrics,
        )
        random.seed(31)
        seed = NarrativeManager.select_foreshadowing_seed(projected)
        assert seed and seed["activation_week"] == 9
        assert "activated" not in state.world_projection_state["world"]["foreshadowing_seeds"][0]
        restored = PlayerState.from_dict(candidate.to_dict())
        projected.foreshadowing_seeds = resolve_world_context(
            restored
        ).hard_world_model.hard_foreshadowing_seeds
        assert projected.foreshadowing_seeds[0]["activated"]
        random.seed(31)
        assert NarrativeManager.select_foreshadowing_seed(projected) is None
    finally:
        random.setstate(before)
        reset_features()


def test_daily_transaction_keeps_completed_history_through_commit_and_rollback():
    from src.game.round.event_generator import RoundEventGenerator

    live = PlayerState(
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=1),
        day_history=[{"day_index": 0, "postprocessing_status": "pending"}],
    )
    original = live.model_copy(deep=True)
    staged = original.model_copy(deep=True)
    staged.current_event_data = {"event_id": "day-1"}
    day = live.day_history[0]
    day["postprocessing_status"] = "complete"
    live.pending_storylines.append({"description": "旧钥匙"})
    RoundEventGenerator._apply_daily_changes(live, original, staged)
    assert live.current_event_data == {"event_id": "day-1"}
    assert live.day_history[0] is day
    assert live.pending_storylines == [{"description": "旧钥匙"}]

    day["summary"] = "母亲等他回家"
    live.pending_storylines[0]["description"] = "母亲还在等"
    RoundEventGenerator._apply_daily_changes(live, staged, original)
    assert live.current_event_data is None
    assert live.day_history[0]["summary"] == "母亲等他回家"
    assert live.pending_storylines == [{"description": "母亲还在等"}]


def test_character_introduction_merges_live_recognition_and_undo_is_scoped():
    from src.game.round.event_generator import RoundEventGenerator

    live = PlayerState(relationships={"林岚": 40})
    before = live.model_copy(deep=True)
    staged = before.model_copy(deep=True)
    staged.relationships.update({"林岚": 48, "陈诚": 55, "李明": 41})
    live.relationships.update({"林岚": 45, "陆远": 60, "李明": 41})
    written = RoundEventGenerator._apply_daily_changes(live, before, staged)
    assert live.relationships == {"林岚": 45, "陆远": 60, "陈诚": 55, "李明": 41}
    RoundEventGenerator._apply_daily_changes(live, staged, before, written)
    assert live.relationships == {"林岚": 45, "陆远": 60, "李明": 41}
