"""Real-database contracts for SSE-visible rewrite and recovery state."""

import pytest

from config.settings import settings
from src.ai.models import EventOption, GameEvent, StoryDeliveryNotice
from src.api.routers.gameplay.sse_helpers import (
    _set_generation_resume_view,
    persist_rewritten_current_event,
)
from src.database.models import Game, SessionLocal, init_db
from src.database.singletons import get_game_db
from src.game.state import PlayerState

pytestmark = [pytest.mark.integration]


@pytest.fixture(scope="module", autouse=True)
def _initialize_real_database() -> None:
    """Create the tables these contracts exercise in the real database.

    The contracts write through the production ``SessionLocal`` engine and
    reload through ``get_game_db()``, so the schema must exist first. The
    data directory may not exist in a fresh checkout, so create it before
    the first connection.
    """
    settings.DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    init_db()


class _GameLoop:
    def __init__(self, player_state: PlayerState, current_event: GameEvent) -> None:
        self.player_state = player_state
        self.current_event = current_event

    def get_state(self) -> PlayerState:
        return self.player_state


def _create_game(player_state: PlayerState) -> int:
    session = SessionLocal()
    try:
        game = Game(language="zh", initial_state=player_state.to_dict())
        session.add(game)
        session.commit()
        return int(game.game_id)
    finally:
        session.close()


def _event(description: str) -> GameEvent:
    return GameEvent(
        event_description=description,
        options=[
            EventOption(text="继续调查", effects={"knowledge": 3}),
            EventOption(text="暂时离开", effects={"mood": 1}),
        ],
    )


def test_rewritten_current_event_survives_real_database_reload() -> None:
    state = PlayerState(
        player_name="林岚",
        age=27,
        week=3,
        current_round=1,
        current_event_data={
            "event_description": "旧版本故事",
            "story_text": "旧版本故事",
            "scene_id": "scene-rewrite-contract",
            "delivery_notice": {
                "code": "SOFT_VALIDATION_FALLBACK",
                "summary": "旧提示",
                "reason": "旧原因",
                "retryable": True,
                "attempts_used": 3,
            },
            "options": [
                {"text": "继续调查", "effects": {"knowledge": 3}},
                {"text": "暂时离开", "effects": {"mood": 1}},
            ],
        },
    )
    game_id = _create_game(state)
    current_event = _event("旧版本故事")
    current_event.delivery_notice = StoryDeliveryNotice(
        summary="旧提示",
        reason="旧原因",
        attempts_used=3,
    )
    loop = _GameLoop(state, current_event)

    persist_rewritten_current_event(loop, game_id, "重写后的最终故事")

    loaded = get_game_db().load_game_state(game_id)
    assert loop.current_event.event_description == "重写后的最终故事"
    assert loop.current_event.delivery_notice is None
    assert loaded is not None
    assert loaded["current_event_data"] == {
        "event_description": "重写后的最终故事",
        "story_text": "重写后的最终故事",
        "scene_id": "scene-rewrite-contract",
        "options": [
            {"text": "继续调查", "effects": {"knowledge": 3}, "likely_choice": False},
            {"text": "暂时离开", "effects": {"mood": 1}, "likely_choice": False},
        ],
    }


def test_failed_generation_resume_view_survives_real_database_reload() -> None:
    state = PlayerState(player_name="周宁", age=31, week=6, current_round=2)
    game_id = _create_game(state)
    loop = _GameLoop(state, _event("等待生成的故事"))

    _set_generation_resume_view(loop, game_id, "failed", "provider timeout")

    loaded = get_game_db().load_game_state(game_id)
    assert loaded is not None
    assert loaded["resume_view"] == {
        "phase": "failed",
        "story_text": "",
        "round_summary": "",
        "summary_text": "",
        "error": "provider timeout",
        "completed_week": 6,
        "completed_round": 2,
    }


def test_generating_and_options_views_only_advance_with_real_save() -> None:
    state = PlayerState(player_name="周宁", age=31, week=8, current_round=3)
    game_id = _create_game(state)
    loop = _GameLoop(state, _event("等待生成的故事"))

    assert _set_generation_resume_view(loop, game_id, "generating")
    assert loop.player_state.resume_view == {
        "phase": "generating",
        "story_text": "",
        "round_summary": "",
        "summary_text": "",
        "error": "",
        "completed_week": 8,
        "completed_round": 3,
    }
    assert get_game_db().load_game_state(game_id)["resume_view"] == state.resume_view
    assert _set_generation_resume_view(loop, game_id, "options")
    assert state.resume_view is None
    assert get_game_db().load_game_state(game_id).get("resume_view") is None
