"""A rejected cache handoff can safely return to the original uncommitted menu."""

import json

import pytest
from sqlalchemy import event

from src.api.routers.gameplay.sse_helpers import stream_choice
from src.database.models import DailyRecommendedPrefetch, SessionLocal
from src.game.story_edit import story_source_digest
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from tests import test_daily_chapter_prefetch as chapters
from tests.test_daily_chapter_prefetch import _change, _claim, _ready, _saved

_switches = chapters._switches
game = chapters.game

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _choice_error(loop, *, revision=1, reconnect=False):
    messages = [
        frame async for frame in stream_choice(
            loop, 1, loop.game_id, event_id=loop.current_event.event_id, revision=revision,
            last_event_id=-1 if reconnect else None,
        )
    ]
    assert not any("event: complete" in frame for frame in messages)
    assert "event: error" in messages[-1]
    return json.loads(messages[-1].split("data: ", 1)[1])


@pytest.mark.parametrize("switch_length", [False, True])
async def test_choice_recovers_changed_length_but_reports_a_proven_rollback_for_a_lost_task(
    game, db_engine, switch_length,
):
    task_id, token = _claim(game)
    _ready(task_id, token)
    source = game.current_event.model_copy(deep=True)
    changed = []

    def switch_before_commit(connection, cursor, statement, parameters, context, executemany):
        if not changed and statement.startswith("UPDATE games SET updated_at = updated_at"):
            changed.append(True)
            if switch_length:
                _change(game, "listen", live=False)
            else:
                with SessionLocal.begin() as db:
                    assert DailyRecommendedPrefetchRepository(db).invalidate_task(task_id)

    event.listen(db_engine, "before_cursor_execute", switch_before_commit)
    try:
        if switch_length:
            messages = [
                frame async for frame in stream_choice(
                    game, 1, game.game_id, event_id=source.event_id, revision=source.revision,
                )
            ]
        else:
            failure = await _choice_error(game)
    finally:
        event.remove(db_engine, "before_cursor_execute", switch_before_commit)
    assert changed == [True]
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"
    if switch_length:
        assert sum("event: complete" in frame for frame in messages) == 1
        assert not any("event: error" in frame for frame in messages)
        saved = _saved(game)
        assert saved["daily_chapter_length"] == "listen"
        assert saved["current_event_data"] is game.current_event is None
        receipt, = saved["day_history"]
        assert receipt["choice_option_index"] == 1 and not receipt["choice_result"]["prefetch_hit"]
        return
    assert failure["error"] == "stale_event_prefetch"
    assert game.current_event == source and game.player_state.timeline["day_index"] == 0
    assert _saved(game)["day_history"] == []
    assert failure["code"] == "DAILY_CHOICE_NOT_COMMITTED"
    assert failure["option_index"] == 1
    assert failure["source_digest"] == story_source_digest(source, game.player_state.save_branch)


@pytest.mark.parametrize("revision,reconnect", [(2, False), (1, True)])
async def test_stale_revision_or_reconnect_is_not_a_transaction_rollback(game, revision, reconnect):
    failure = await _choice_error(game, revision=revision, reconnect=reconnect)
    assert failure.get("code") != "DAILY_CHOICE_NOT_COMMITTED"
    assert "source_digest" not in failure
    assert _saved(game)["day_history"] == []


async def test_saved_choice_read_checks_owner_and_ignores_older_live_session(game):
    from fastapi import HTTPException

    from src.api.routers import games
    from src.api.session_store import session_store
    from src.database.models import Game, User
    from src.database.singletons import get_game_db
    from src.game.round.daily_choice_processor import project_daily_choice
    from tests.test_daily_recommended_prefetch import _next_event

    with SessionLocal.begin() as db:
        reader = User(private_id="rollback-owner", public_id="recovery")
        db.add(reader)
        db.flush()
        owner_id = reader.user_id
        db.get(Game, game.game_id).user_id = owner_id
    _change(game, "listen", live=False)
    session_store.put(game.game_id, game, user_id=owner_id)
    try:
        with pytest.raises(HTTPException) as denied:
            await games.read_saved_choice(game.game_id, owner_id + 1)
        assert denied.value.status_code == 404
        original = await games.read_saved_choice(game.game_id, owner_id)
        assert original.current_event["event_id"] == game.current_event.event_id
        assert original.daily_chapter_length == "listen"
        assert "last_story_rewrite" not in original.player_state

        committed = project_daily_choice(game.player_state, game.current_event, option_index=1).state
        committed.current_event_data = _next_event().model_dump()
        assert get_game_db().save_game_progress(game.game_id, committed)
        before = _saved(game)
        current = await games.read_saved_choice(game.game_id, owner_id)
        assert current.current_event["event_id"] == _next_event().event_id
        assert current.player_state["timeline"]["day_index"] == 1
        assert current.player_state["day_history"][-1]["choice_option_index"] == 1
        assert current.daily_chapter_length == "listen"
        assert session_store.get(game.game_id, owner_id).game_loop is game
        assert game.player_state.timeline["day_index"] == 0
        assert _saved(game) == before
    finally:
        session_store.remove(game.game_id, owner_id)


async def test_storage_failure_does_not_authorize_a_return_to_options(game, db_engine):
    task_id, token = _claim(game)
    _ready(task_id, token)
    with db_engine.begin() as db:
        db.exec_driver_sql(
            "CREATE TRIGGER interrupt_choice BEFORE INSERT ON game_states "
            "BEGIN SELECT RAISE(ABORT, 'stale_event_prefetch'); END"
        )
    try:
        failure = await _choice_error(game)
    finally:
        with db_engine.begin() as db:
            db.exec_driver_sql("DROP TRIGGER interrupt_choice")
    assert failure.get("code") != "DAILY_CHOICE_NOT_COMMITTED"
    assert "source_digest" not in failure
    assert _saved(game)["day_history"] == []
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "story_ready"
