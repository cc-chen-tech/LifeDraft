"""Provider-free GameLoop saved-event recovery contracts."""

from types import SimpleNamespace

import pytest

from config.feature_flags import reset_features, set_feature
from src.game.game_loop import GameLoop

pytestmark = [pytest.mark.unit]


def _loop() -> GameLoop:
    return GameLoop(ai_generator=SimpleNamespace())


def _event_data(options: list[dict[str, object]]) -> dict[str, object]:
    return {"event_description": "Saved event.", "options": options}


def test_load_game_restores_valid_saved_current_event() -> None:
    loop = _loop()

    state = loop.load_game(
        {
            "player_name": "Lin",
            "week": 2,
            "current_round": 1,
            "current_event_data": _event_data(
                [{"text": "Continue", "effects": {}}, {"text": "Wait", "effects": {}}]
            ),
            "round_history": [],
            "decision_history": [],
            "yearly_summaries": [],
        }
    )

    assert loop.current_event is not None
    assert loop.current_event.event_description == "Saved event."
    assert state.current_event_data is not None
    assert loop.last_event_week == 2


def test_load_game_carries_verified_save_point_marker_into_projection_layer(
    monkeypatch,
) -> None:
    observed = []
    monkeypatch.setattr(
        GameLoop,
        "_retry_pending_daily_postprocessing",
        lambda _self: None,
    )
    monkeypatch.setattr(
        GameLoop,
        "_reconcile_daily_world_projections",
        lambda self, _state: observed.append(
            self.player_state.world_projection_state.get("rewind_from_state_id")
        ),
    )
    set_feature("daily_world_projection_v1", True)
    try:
        loop = _loop()
        state = loop.load_game(
            {
                "_game_id": 8,
                "_loaded_save_point_state_id": 73,
                "timeline_version": 2,
                "current_event_data": None,
                "round_history": [],
                "decision_history": [],
                "yearly_summaries": [],
            }
        )
    finally:
        reset_features()

    assert observed == [73]
    assert state.world_projection_state["rewind_from_state_id"] == 73


@pytest.mark.parametrize("answer", [None, {"choice": "Continue"}, {"choice_option_index": 0}])
def test_load_game_clears_only_answered_current_event_in_history(answer: dict | None) -> None:
    loop = _loop()
    row = {"week": 2, "round": 1, "event_description": "Saved event.", **(answer or {})}

    state = loop.load_game(
        {
            "player_name": "Lin",
            "week": 2,
            "current_round": 1,
            "current_event_data": _event_data(
                [{"text": "Continue", "effects": {}}, {"text": "Wait", "effects": {}}]
            ),
            "round_history": [row],
            "decision_history": [],
            "yearly_summaries": [],
        }
    )

    assert state.round_history == [row]
    if answer is None:
        assert state.current_event_data is not None
        assert loop.current_event is not None
        assert loop.current_event.event_description == row["event_description"]
        assert [item.text for item in loop.current_event.options] == ["Continue", "Wait"]
        assert loop.last_event_week == 2
    else:
        assert state.current_event_data is None
        assert loop.current_event is None
        assert loop.last_event_week == 1


def test_load_game_recovers_partial_event_when_saved_options_are_invalid() -> None:
    loop = _loop()

    loop.load_game(
        {
            "player_name": "Lin",
            "week": 2,
            "current_round": 1,
            "current_event_data": _event_data([{"text": "Only option", "effects": {}}]),
            "round_history": [],
            "decision_history": [],
            "yearly_summaries": [],
        }
    )

    assert loop.current_event is not None
    assert loop.current_event.event_description == "Saved event."
    assert [option.text for option in loop.current_event.options] == ["Only option"]


def test_load_game_without_saved_event_allows_current_week_generation() -> None:
    loop = _loop()

    loop.load_game(
        {
            "player_name": "Lin",
            "week": 4,
            "current_round": 0,
            "current_event_data": None,
            "round_history": [],
            "decision_history": [],
            "yearly_summaries": [],
        }
    )

    assert loop.current_event is None
    assert loop.last_event_week == 3
    assert loop.last_year_start_week == 0


def test_load_game_restores_year_boundary_from_latest_summary() -> None:
    loop = _loop()

    loop.load_game(
        {
            "player_name": "Lin",
            "week": 54,
            "current_round": 0,
            "current_event_data": None,
            "round_history": [],
            "decision_history": [{"week": 54}],
            "yearly_summaries": [{"end_week": 51, "summary": "Year one."}],
        }
    )

    assert loop.last_year_start_week == 52
    assert loop.last_event_week == 54


def test_start_new_game_resets_event_tracking_for_default_state() -> None:
    loop = _loop()
    loop.current_event = object()  # type: ignore[assignment]
    loop.last_event_week = 99

    state = loop.start_new_game()

    assert state.current_event_data is None
    assert loop.current_event is None
    assert loop.last_event_week == -1


def test_start_new_game_uses_supplied_state_and_clears_saved_event() -> None:
    loop = _loop()

    state = loop.start_new_game(
        {
            "player_name": "Lin",
            "week": 5,
            "current_round": 2,
            "current_event_data": _event_data(
                [{"text": "Continue", "effects": {}}, {"text": "Wait", "effects": {}}]
            ),
        }
    )

    assert state.player_name == "Lin"
    assert state.week == 5
    assert state.current_event_data is None


def test_start_new_game_initializes_characters_from_relationship_settings() -> None:
    state = _loop().start_new_game(
        {
            "player_name": "Lin",
            "character_settings": {
                "relationships": {
                    "key_people": [{"name": "Wei", "role": "friend", "relationship": "ally"}]
                }
            },
        }
    )

    assert "Wei" in state.characters


def test_load_game_initializes_relationship_characters_and_style_id() -> None:
    loop = _loop()

    state = loop.load_game(
        {
            "player_name": "Lin",
            "week": 1,
            "current_round": 0,
            "current_event_data": None,
            "round_history": [],
            "decision_history": [],
            "yearly_summaries": [],
            "narrative_style_id": "chinese_classic_saga",
            "character_settings": {
                "relationships": {
                    "key_people": [{"name": "Wei", "role": "friend", "relationship": "ally"}]
                }
            },
        }
    )

    assert "Wei" in state.characters
    assert loop.narrative_style_id == "chinese_classic_saga"


def test_load_game_drops_saved_event_without_description() -> None:
    loop = _loop()

    loop.load_game(
        {
            "player_name": "Lin",
            "week": 1,
            "current_round": 0,
            "current_event_data": {"options": []},
            "round_history": [],
            "decision_history": [],
            "yearly_summaries": [],
        }
    )

    assert loop.current_event is None


def test_old_yearly_text_cannot_prevent_a_save_from_opening():
    loop = _loop()
    loop.load_game({
        "player_name": "Lin", "week": 53,
        "yearly_summaries": [{"end_week": 47, "summary": "Year one."}, "一份旧年度回顾。"],
    })
    assert loop.last_year_start_week == 48
    assert loop.player_state.yearly_summaries[-1] == "一份旧年度回顾。"
