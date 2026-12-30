"""Deleting a saved game must retire its identity and in-flight work."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import sqlite3
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError

from src.database.game_repository import GameRepository
from src.database.models import (
    Base,
    DailyRecommendedPrefetch,
    DailyWorldProjection,
    DailyWorldProjectionAttempt,
    Game,
    GeneratedVoiceAsset,
    PortraitImageGenerationJob,
    SessionLocal,
    User,
    VoiceReadingJob,
    VoiceReadingProgress,
)
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from src.services.daily_world_projection import MAX_DAILY_MODEL_CALLS
from src.services.daily_world_projection_repository import (
    AttemptReservationStatus,
    DailyWorldProjectionRepository,
    ProjectionIdentity,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture
def games(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'games.sqlite'}")
    Base.metadata.create_all(engine)
    original = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=engine)
    try:
        with SessionLocal.begin() as db:
            db.add_all(
                User(user_id=i, private_id=uuid4().hex, public_id=f"user{i}")
                for i in (1, 2)
            )
        yield GameRepository()
    finally:
        SessionLocal.configure(bind=original)
        engine.dispose()


def _projection(db, game_id, day=0):
    return DailyWorldProjectionRepository(db).ensure_projection(
        ProjectionIdentity(
            game_id=game_id, event_id=f"day-{day}-{uuid4().hex}", revision=1, day_index=day
        ),
        "content-hash",
    )


def test_recreated_game_does_not_inherit_reservations(games):
    old = games.create_game(user_id=1)
    now = datetime.utcnow() + timedelta(minutes=1)
    with SessionLocal.begin() as db:
        repo = DailyWorldProjectionRepository(db)
        for day in range(MAX_DAILY_MODEL_CALLS):
            task = _projection(db, old, day)
            attempt = repo.start_attempt(task.projection_id, old, now)
            repo.finish_attempt(attempt, "success", None, now)
            task.status = "applied"
    assert games.delete_saved_game(old, 1)
    new = games.create_game(user_id=2)
    with SessionLocal.begin() as db:
        repo = DailyWorldProjectionRepository(db)
        task = _projection(db, new)
        [claim] = repo.claim_due(now, "new-worker", 1)
        assert claim.projection_id == task.projection_id
        reservation = repo.reserve_attempt_slot(
            claim.projection_id, new, now - timedelta(hours=1), now + timedelta(hours=1), now,
            max_attempts=MAX_DAILY_MODEL_CALLS, worker_id="new-worker",
            source_hash=claim.source_hash, lease_until=now + timedelta(minutes=5),
        )
        assert reservation.status is AttemptReservationStatus.RESERVED
        assert new != old
        assert db.query(DailyWorldProjectionAttempt).filter_by(game_id=new).count() == 1


def test_delete_fences_pending_and_running_work_in_one_transaction(games):
    old = games.create_game(user_id=1)
    sibling = games.create_game(user_id=2)
    now = datetime.utcnow() + timedelta(minutes=1)
    with SessionLocal.begin() as db:
        db.get(User, 1).last_active_game_id = old
        db.get(User, 2).last_active_game_id = sibling
        task = _projection(db, old)
        [claim] = DailyWorldProjectionRepository(db).claim_due(now, "late-worker", 1)
        assert claim.projection_id == task.projection_id
        _projection(db, old, 1)
        ready = _projection(db, old, 2)
        ready.status = "ready"
        live = _projection(db, sibling)
        cache = DailyRecommendedPrefetchRepository(db)
        prefetch = cache.enqueue(
            game_id=old, user_id=1, event_id=claim.event_id, revision=1,
            day_index=0, option_index=0, state_fingerprint="fingerprint",
        )
        token = cache.claim(prefetch.prefetch_id)
        assert token
        old_id, old_hash = claim.projection_id, claim.source_hash
        prefetch_id, live_id = prefetch.prefetch_id, live.projection_id
        ready_id = ready.projection_id

    assert not games.delete_saved_game(old, 2)
    assert games.delete_saved_game(old, 1)
    assert games.get_game(old) is None
    with SessionLocal.begin() as db:
        repo = DailyWorldProjectionRepository(db)
        assert not repo.mark_retryable(
            old_id, "late-worker", "late", now, source_hash=old_hash, now=now
        )
        assert not DailyRecommendedPrefetchRepository(db).mark_story_ready(
            prefetch_id, token, {"event_id": "stale"}
        )
        assert db.get(DailyWorldProjection, ready_id).status == "superseded"
        assert db.get(User, 1).last_active_game_id is None
        assert db.get(User, 2).last_active_game_id == sibling
        assert [row.projection_id for row in repo.claim_due(now, "next-worker", 10)] == [
            live_id
        ]


def test_legacy_orphan_does_not_become_the_next_game(games):
    with SessionLocal.begin() as db:
        _projection(db, 1)
        db.add(PortraitImageGenerationJob(game_id=2, user_id=1, request_json={}))
        db.add(VoiceReadingProgress(
            user_id=1, game_id=3, day_index=0, text_hash="unchanged", voice_id="reader",
            position_ms=41_000,
        ))
        db.add(DailyRecommendedPrefetch(
            user_id=1, game_id=4, event_id="day-0", day_index=0, revision=1,
            option_index=0, state_fingerprint="cached-state", status="ready",
        ))
        db.add(VoiceReadingJob(
            user_id=1, context_json={"game_id": 5}, text_hash="content",
            voice_id="reader", status="ready",
        ))
        db.add(GeneratedVoiceAsset(
            user_id=1, context_json={"game_id": 6}, source_type="story", text_hash="content",
            voice_id="reader", provider="local", model="local", storage_path="example.wav",
            duration_ms=42_000, status="ready",
        ))
    created = {games.create_game(user_id=1) for _ in range(6)}
    assert not created.intersection({1, 2, 3, 4, 5, 6})
    with SessionLocal() as db:
        assert db.query(Game).count() == 6
        assert db.query(VoiceReadingProgress).one().position_ms == 41_000
        assert db.query(DailyWorldProjection).one().game_id == 1
        repo = DailyWorldProjectionRepository(db)
        now = datetime.utcnow() + timedelta(minutes=1)
        assert not repo.claim_due(now, "new-worker", 10)
        orphan = db.query(DailyWorldProjection).one()
        orphan.status = "running"
        orphan.lease_owner = "old-worker"
        orphan.lease_expires_at = now + timedelta(minutes=5)
        reservation = repo.reserve_attempt_slot(
            orphan.projection_id, orphan.game_id, now - timedelta(hours=1),
            now + timedelta(hours=1), now, max_attempts=MAX_DAILY_MODEL_CALLS,
            worker_id="old-worker", source_hash=orphan.source_hash,
            lease_until=now + timedelta(minutes=5),
        )
        assert reservation.status is AttemptReservationStatus.FENCED


def test_legacy_delete_before_first_new_save_keeps_the_counter_across_restart(games):
    engine = SessionLocal.kw["bind"]
    query = "SELECT sql FROM sqlite_master WHERE type='table' AND name='games'"
    with engine.begin() as db:
        db.exec_driver_sql("DROP TABLE game_id_watermark")
        db.exec_driver_sql("INSERT INTO games (game_id, user_id) VALUES (47, 1)")
        original = db.exec_driver_sql(query).scalar_one()
    for _ in range(2):
        Base.metadata.create_all(engine, checkfirst=True)
    with engine.connect() as db:
        assert db.exec_driver_sql(query).scalar_one() == original
    assert games.delete_saved_game(47, 1)
    engine.dispose()
    with SessionLocal.begin() as db:
        anonymous = Game(initial_state={})
        db.add(anonymous)
        db.flush()
        assert anonymous.game_id > 47
    assert games.get_game(anonymous.game_id).user_id is None


def test_concurrent_creators_allocate_once_per_save(games):
    barrier = Barrier(4)

    def create(owner):
        barrier.wait(timeout=5)
        return games.create_game(user_id=owner)

    with ThreadPoolExecutor(max_workers=4) as pool:
        first = list(pool.map(create, [1, 2, 1, 2]))
        for game_id, owner in zip(first, [1, 2, 1, 2]):
            assert games.delete_saved_game(game_id, owner)
        second = list(pool.map(create, [2, 1, 2, 1]))
    assert len(set(first + second)) == 8
    assert min(second) > max(first)


@pytest.mark.parametrize("foreign_keys", [False, True])
def test_delete_failure_rolls_back_all_fences(games, foreign_keys):
    if foreign_keys:
        engine = SessionLocal.kw["bind"]

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        engine.dispose()
    old = games.create_game(user_id=1)
    with SessionLocal.begin() as db:
        db.get(User, 1).last_active_game_id = old
        _projection(db, old)
        if not foreign_keys:
            db.connection().exec_driver_sql(
                "CREATE TRIGGER retain_game BEFORE DELETE ON games "
                "BEGIN SELECT RAISE(ABORT, 'retain for audit'); END"
            )
    reason = "FOREIGN KEY constraint failed" if foreign_keys else "retain for audit"
    with pytest.raises(IntegrityError, match=reason):
        games.delete_saved_game(old, 1)
    with SessionLocal() as db:
        assert db.get(Game, old).user_id == 1
        assert db.get(User, 1).last_active_game_id == old
        assert db.query(DailyWorldProjection).one().status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("select_sibling", [False, True])
async def test_delete_game_clears_only_its_own_active_pointer(games, select_sibling):
    from src.api.routers.games import delete_game

    old = games.create_game(user_id=1)
    sibling = games.create_game(user_id=1)
    with SessionLocal.begin() as db:
        db.get(User, 1).last_active_game_id = old
        if select_sibling:
            db.connection().exec_driver_sql(
                "CREATE TRIGGER select_next AFTER DELETE ON games "
                f"BEGIN UPDATE users SET last_active_game_id = {sibling} WHERE user_id = 1; END"
            )
    await delete_game(old, user_id=1)
    with SessionLocal() as db:
        assert db.get(User, 1).last_active_game_id == (sibling if select_sibling else None)


@pytest.mark.parametrize("delete_legacy", [False, True])
def test_legacy_writer_above_the_existing_counter_survives_restart(games, delete_legacy):
    assert games.create_game(user_id=1) < 70
    engine = SessionLocal.kw["bind"]
    with engine.begin() as db:
        db.exec_driver_sql("INSERT INTO games (game_id, user_id) VALUES (70, 1)")
        if delete_legacy:
            db.exec_driver_sql("DELETE FROM games WHERE game_id = 70")
    engine.dispose()
    assert games.create_game(user_id=2) > 70


@pytest.mark.parametrize("allow_json1", [False, True])
def test_old_voice_metadata_cannot_block_seeding(games, allow_json1):
    engine = SessionLocal.kw["bind"]
    with SessionLocal.begin() as db:
        for i, value in enumerate([41, 2**63 - 1, 2**70, "1e99", {}, -4, None]):
            db.add(VoiceReadingJob(
                user_id=1, context_json={"game_id": value}, text_hash=f"content-{i}",
                voice_id="reader", status="ready",
            ))
        db.flush()
        db.connection().exec_driver_sql(
            "UPDATE voice_reading_jobs SET context_json = '{' WHERE text_hash = 'content-6'"
        )
    engine.dispose()
    if not allow_json1:
        @event.listens_for(engine, "connect")
        def reject_json_functions(connection, _):
            def authorizer(action, arg1, arg2, *rest):
                if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").startswith("json"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            connection.set_authorizer(authorizer)

    assert games.create_game(user_id=2) == 42


def test_active_game_target_must_still_be_owned(games):
    from src.database.session_repository import SessionRepository

    sessions = SessionRepository()
    live = games.create_game(user_id=1)
    removed = games.create_game(user_id=1)
    other = games.create_game(user_id=2)
    assert sessions.set_active_game(1, live)
    assert games.delete_saved_game(removed, 1)
    assert not sessions.set_active_game(1, removed)
    assert not sessions.set_active_game(1, other)
    assert sessions.get_active_game(1) == live


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "deletion"),
    [(route, at) for route in ("state", "load", "active") for at in ("hot", "projection")]
    + [("load", "activation"), ("state", "preview"), ("active", "rewind")],
)
async def test_read_does_not_reattach_a_game_deleted_on_another_worker(games, route, deletion):
    from httpx import ASGITransport, AsyncClient

    from src.api.deps import create_token
    from src.api.main import app
    from src.api.session_store import session_store
    from src.database.singletons import get_game_db
    from src.game.state import PlayerState

    engine = SessionLocal.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    db = get_game_db()
    game = games.create_game(user_id=1)
    sibling = games.create_game(user_id=1)
    state = PlayerState(player_name="test-owner", age=25, life_vision="keep a journal")
    assert db.save_game_progress(game, state)
    active = game if route == "active" else sibling
    assert db.set_active_game(1, active)
    path = f"/api/games/{game}"
    url = {"load": path, "state": path + "/state", "active": "/api/games/active"}[route]
    removed = False
    projections = 0

    def delete_from_other_connection(conn, cursor, statement, *args):
        nonlocal removed, projections
        if "JSON_EXTRACT" in statement:
            projections += 1
        if not removed and (
            (deletion == "projection" and projections == 1)
            or (deletion == "rewind" and projections == 2)
            or (deletion == "preview" and "FROM game_states" in statement)
            or (deletion == "activation" and statement.startswith("UPDATE users"))
        ):
            removed = True
            assert games.delete_saved_game(game, 1)

    headers = {"Authorization": f"Bearer {create_token(1)}"}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as api:
            if deletion in ("hot", "rewind", "preview"):
                assert (await api.get(path + "/state")).status_code == 200
            if deletion == "hot":
                removed = games.delete_saved_game(game, 1)
            if deletion in ("rewind", "preview"):
                from src.api.services.save_point_preview import open_preview
                from src.database.save_point_repository import SavePointRepository

                point = db.create_save_point(game, 1, state)
                if deletion == "preview":
                    open_preview(point, 1)
                else:
                    source, _ = SavePointRepository().select_save_point(point, 1)
                    assert db.save_game_progress(game, state, restore=source)
            hook = "before_cursor_execute" if deletion == "activation" else "after_cursor_execute"
            event.listen(engine, hook, delete_from_other_connection)
            try:
                result = await api.get(url)
            finally:
                event.remove(engine, hook, delete_from_other_connection)
            assert removed and result.status_code == 404 and state.player_name not in result.text
            assert (await api.get(path + "/state")).status_code == 404
            assert session_store.get(game, 1) is None
            with SessionLocal() as check:
                assert check.get(User, 1).last_active_game_id == (None if active == game else sibling)
    finally:
        session_store.remove(game, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", ["users", "games"])
async def test_deleted_active_game_does_not_clear_a_concurrent_selection(games, reading):
    from fastapi import HTTPException, Request

    from src.api.routers.games import get_active_game
    from src.database.singletons import get_game_db

    engine = SessionLocal.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    db = get_game_db()
    gone = games.create_game(user_id=1)
    sibling = games.create_game(user_id=1)
    assert db.set_active_game(1, gone)
    switched = False

    def select_sibling(conn, cursor, statement, *args):
        nonlocal switched
        if not switched and f"FROM {reading}" in statement:
            switched = True
            assert games.delete_saved_game(gone, 1)
            assert db.set_active_game(1, sibling)

    event.listen(engine, "after_cursor_execute", select_sibling)
    try:
        with pytest.raises(HTTPException) as err:
            await get_active_game(Request({"type": "http", "headers": []}), 1)
    finally:
        event.remove(engine, "after_cursor_execute", select_sibling)
    assert switched and err.value.status_code == 404
    assert db.get_active_game(1) == sibling


@pytest.mark.asyncio
@pytest.mark.parametrize("hook", ["before_cursor_execute", "after_cursor_execute", "after_commit"])
@pytest.mark.parametrize("handover", ["preview", "clear"])
async def test_load_response_and_activation_agree_across_handover(games, hook, handover):
    from fastapi import HTTPException

    from src.api.routers.games import load_game
    from src.api.services.save_point_preview import open_preview
    from src.api.session_store import session_store
    from src.database.singletons import get_game_db
    from src.game.state import PlayerState

    engine = SessionLocal.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    db = get_game_db()
    game, sibling = (games.create_game(user_id=1) for _ in range(2))
    point = db.create_save_point(game, 1, PlayerState(player_name="test", age=23))
    assert point and db.set_active_game(1, sibling)
    changed = False

    committed = hook == "after_commit"

    def supersede(*args):
        nonlocal changed
        if changed or (not committed and not args[2].startswith("UPDATE users")):
            return
        changed = True
        if handover == "preview":
            open_preview(point, 1)
        else:
            assert session_store.remove(game, 1)

    target = SessionLocal if committed else engine
    event.listen(target, hook, supersede)
    try:
        if committed:
            loaded = await load_game(game, 1)
            assert loaded.game_id == game and loaded.player_state["age"] == 23
            assert db.get_active_game(1) == game
        else:
            with pytest.raises(HTTPException) as error:
                await load_game(game, 1)
            assert error.value.status_code == 409 and db.get_active_game(1) == sibling
        assert changed
        current = session_store.get(game, 1)
        if handover == "clear":
            assert current is None
        else:
            assert current is not None and current.preview is not None
    finally:
        event.remove(target, hook, supersede)
        session_store.remove(game, 1)
