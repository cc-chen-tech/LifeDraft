"""Exact saved-phase recovery contracts for P1-4."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api.routers.gameplay.events import (
    _require_resume_view_acknowledged,
    acknowledge_resume_view,
)
from src.api.routers.gameplay.sse_helpers import _set_generation_resume_view
from src.api.routers.games import _mark_orphaned_generation_interrupted
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import saved_story

pytestmark = [pytest.mark.unit]


def test_player_state_serializes_exact_resume_view() -> None:
    state = PlayerState(
        week=3,
        current_round=1,
        resume_view={
            "phase": "result",
            "story_text": "第4周周一完整结果",
            "completed_week": 3,
            "completed_round": 0,
        },
    )

    restored = PlayerState.from_dict(state.to_dict())

    assert restored.resume_view == state.resume_view


def test_event_generation_is_blocked_while_saved_result_awaits_user() -> None:
    game_loop = SimpleNamespace(
        player_state=PlayerState(resume_view={"phase": "result"})
    )

    with pytest.raises(HTTPException) as exc_info:
        _require_resume_view_acknowledged(game_loop)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "saved_view_pending"


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_acknowledge_clears_and_persists_saved_result() -> None:
    with saved_story() as (game_id, user_id, loop, _):
        loop.player_state.resume_view = {"phase": "result", "story_text": "结果"}
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        response = await acknowledge_resume_view(game_id, user_id=user_id)
        assert response == {"acknowledged": True}
        assert loop.player_state.resume_view is None
        assert get_game_db().load_saved_game(game_id, user_id)["resume_view"] is None


@pytest.mark.usefixtures("isolated_story_settings")
def test_generation_and_failure_markers_are_persisted() -> None:
    with saved_story(current=False) as (game_id, user_id, loop, _):
        assert _set_generation_resume_view(loop, game_id, "generating")
        assert get_game_db().load_saved_game(game_id, user_id)["resume_view"]["phase"] == "generating"
        assert _set_generation_resume_view(loop, game_id, "failed", "provider timeout")
        marker = get_game_db().load_saved_game(game_id, user_id)["resume_view"]
        assert marker == loop.player_state.resume_view
        assert marker["phase"] == "failed" and marker["error"] == "provider timeout"


def test_orphaned_generating_marker_becomes_retryable_failure() -> None:
    player_state = PlayerState(
        resume_view={"phase": "generating", "story_text": "已保存的部分正文"}
    )
    game_loop = SimpleNamespace(get_state=lambda: player_state)

    _mark_orphaned_generation_interrupted(game_loop)

    assert player_state.resume_view["phase"] == "failed"
    assert "恢复当前进度" in player_state.resume_view["error"]
    assert player_state.resume_view["story_text"] == "已保存的部分正文"
