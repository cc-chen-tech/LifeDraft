"""A chapter-length change can retire a draft without retiring its game."""

import pytest
from sqlalchemy import event, select

from config.feature_flags import set_feature
from src.ai.budgets import measure_narrative_length
from src.api.routers.games import _set_chapter_length
from src.api.session_store import session_store
from src.database.models import Game, GameState, SessionLocal
from src.database.singletons import get_game_db
from tests.test_daily_chapter_length import chapter_api, start, tea_chapter  # noqa: F401

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


def snapshots(game_id):
    with SessionLocal() as db:
        return db.scalars(
            select(GameState.state_json).filter_by(game_id=game_id).order_by(GameState.state_id)
        ).all()


async def prepared_game(api, monkeypatch):
    monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "1")
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    # Keep the optional cast generator dormant while the built-in story runs.
    loop.player_state.pending_character_introductions = [
        {"character_data": {"name": name}, "introduction_context": "location_change"}
        for name in ("林一", "林二", "林三")
    ]
    assert get_game_db().save_game_progress(game_id, loop.player_state)
    return game_id, session


async def test_disabled_length_preserves_the_ordinary_generation_marker(api, monkeypatch):
    set_feature("daily_listening_length", False)
    game_id, _ = await prepared_game(api, monkeypatch)
    result = await api.post(f"{game_id}/event-sync")
    assert result.is_success and "published_chapter_length" not in result.json()
    initial, generating, published = snapshots(game_id)
    assert initial["resume_view"] is None and published["resume_view"] is None
    assert generating["resume_view"]["phase"] == "generating"
    assert "operation_id" not in generating["resume_view"]


@pytest.mark.parametrize("winner", ["listen", "standard", "new_marker", "new_chapter", "new_branch"])
async def test_length_change_finishes_only_its_generation_and_allows_a_fresh_retry(api, monkeypatch, winner):
    game_id, session = await prepared_game(api, monkeypatch)
    loop = session.game_loop
    length = "standard" if winner == "standard" else "listen"
    if length == "standard":
        assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    engine = SessionLocal.kw["bind"]
    locks = []
    intervening = []

    def change_before_lock(connection, cursor, statement, parameters, context, executemany):
        if not statement.startswith("UPDATE games SET updated_at = updated_at"):
            return
        locks.append(statement)
        if len(locks) == 2:
            with SessionLocal.begin() as writer:
                assert _set_chapter_length(writer.get(Game, game_id), loop.player_state, length)
        if len(locks) == 3 and winner.startswith("new_"):
            # Race the terminal marker itself, after publication was rejected.
            state = snapshots(game_id)[-1]
            if winner == "new_marker":
                state["resume_view"]["operation_id"] = "b" * 32
            elif winner == "new_branch":
                state["save_branch"] = "c" * 32
            else:
                state["current_event_data"] = tea_chapter().model_dump()
                state["resume_view"] = None
            with SessionLocal.begin() as writer:
                writer.add(GameState(game_id=game_id, week=state["week"], age=state["age"], state_json=state))
            intervening.append(state)

    event.listen(engine, "before_cursor_execute", change_before_lock)
    try:
        result = await api.post(f"{game_id}/event-sync")
    finally:
        event.remove(engine, "before_cursor_execute", change_before_lock)
    assert result.status_code == (409 if intervening else 503), result.text
    operation = session.event_generation.current()
    outcome = operation.snapshot_after(-1)
    assert outcome.status == "failed" and not outcome.chunks
    saved = snapshots(game_id)
    assert len(locks) == 3 and saved[1]["resume_view"]["phase"] == "generating"
    assert saved[1]["resume_view"]["operation_id"] == operation.operation_id
    if winner.startswith("new_"):
        assert intervening and saved[2:] == intervening
        assert outcome.failure["code"] == "STALE_EVENT_REVISION" and outcome.failure["retryable"] is False
        assert loop.player_state.resume_view == saved[1]["resume_view"]
        return
    assert all(not row["current_event_data"] for row in saved)
    assert loop.current_event is None
    assert outcome.failure["code"] == "PERSISTENCE_FAILED"
    assert outcome.failure["operation_id"] == operation.operation_id
    assert outcome.failure["retryable"] is True
    for path in (str(game_id), f"{game_id}/state"):
        response = await api.get(path)
        assert response.is_success and not response.json()["current_event"]
        view = response.json()["player_state"]["resume_view"]
        assert view == saved[-1]["resume_view"] == loop.player_state.resume_view
        assert view["phase"] == "failed", (outcome.failure, view)
        assert view["failure"] == outcome.failure
        assert response.json()["daily_chapter_length"] == length

    replay = await api.get(f"{game_id}/event", headers={"Last-Event-ID": "-1"})
    assert "event: error" in replay.text and "event: story" not in replay.text
    assert "PERSISTENCE_FAILED" in replay.text and operation.operation_id in replay.text
    assert session.event_generation.current() is operation and snapshots(game_id) == saved
    if length == "standard":
        # Also retry after a cold reload with no process-local operation.
        assert session_store.remove(game_id, 1)
        loaded = await api.get(str(game_id))
        assert loaded.json()["player_state"]["resume_view"] == saved[-1]["resume_view"]
        session = session_store.get(game_id, 1)
        assert session.event_generation.current() is None and snapshots(game_id) == saved
    retry = await api.post(f"{game_id}/event-sync")
    assert retry.is_success, retry.text
    assert retry.json().get("published_chapter_length", "standard") == length
    size = measure_narrative_length(retry.json()["event_description"], "zh")
    minimum, maximum = (2800, 3200) if length == "listen" else (800, 1400)
    assert minimum <= size <= maximum
    assert session.event_generation.current() is not operation
    latest = snapshots(game_id)[-1]
    assert latest["current_event_data"] == retry.json() and latest["resume_view"] is None
