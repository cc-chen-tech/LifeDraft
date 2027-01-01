"""Per-game reading length, exercised through authenticated requests and SQLite."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic

import httpx
import pytest
from sqlalchemy import create_engine, event, select

from config.feature_flags import reset_features, set_feature
from src.ai.models import GameEvent, RecoverableGameEvent
from src.ai.story_exceptions import StoryGenerationFailure
from src.api.deps import create_token
from src.api.main import app
from src.api.routers.gameplay.sse_helpers import _get_game_state_lock
from src.api.routers.games import _set_chapter_length
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import GenerationSnapshot
from src.api.session_store import session_store
from src.database.models import Base, Game, GameState, SessionLocal, User
from src.database.singletons import get_game_db

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.fixture(name="api")
async def chapter_api(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'length.sqlite'}")
    Base.metadata.create_all(engine)
    previous = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=engine)
    set_feature("daily_listening_length", True)
    set_feature("daily_timeline_v2", True)
    set_feature("daily_recommended_prefetch", False)
    set_feature("daily_world_projection_v1", False)
    set_feature("save_point_confirmation", True)
    try:
        with SessionLocal.begin() as db:
            db.add(User(user_id=1, private_id="reader", public_id="length01"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test/api/games/",
            headers={"Authorization": f"Bearer {create_token(1)}"},
        ) as client:
            yield client
    finally:
        with SessionLocal() as db:
            for game_id in db.scalars(select(Game.game_id)):
                session_store.remove(game_id, 1)
        reset_features()
        SessionLocal.configure(bind=previous)
        engine.dispose()


async def start(api, language="zh"):
    response = await api.post("http://test/api/games", json={
        "language": language, "player_name": "林青", "life_vision": "学会制茶",
        "character_settings": {
            "narrative_style_id": "classical",
            "story_origin": {
                "start_date": "2001-06-08", "starting_age": 21,
                "era_description": "茶乡", "life_stage_description": "刚拜师",
                "world_context": "春茶上市",
            },
        },
    })
    assert response.status_code == 201, response.text
    return response.json()


async def test_length_survives_saves_and_reload_without_overwriting_the_profile_or_quality(api):
    created = await start(api)
    game_id = created["game_id"]
    assert created["daily_chapter_length"] == "standard"
    loop = session_store.get(game_id, 1).game_loop
    generator = loop.ai_generator
    original = loop.player_state.to_dict()
    assert "daily_chapter_length" not in original
    with SessionLocal() as db:
        initial = db.get(Game, game_id).initial_state
    assert (await api.post(f"{game_id}/save")).status_code == 200

    locked = []
    engine = SessionLocal.kw["bind"]

    def on_commit(connection):
        locked.append(_get_game_state_lock(game_id).locked())

    event.listen(engine, "commit", on_commit)
    try:
        response = await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})
    finally:
        event.remove(engine, "commit", on_commit)
    assert response.status_code == 200 and response.json()["success"]
    assert locked == [True]
    assert loop.ai_generator is generator and loop.quality_level == "expert"
    assert loop.player_state.to_dict() == {**original, "daily_chapter_length": "listen"}
    with SessionLocal() as db:
        assert db.get(Game, game_id).initial_state == {**initial, "daily_chapter_length": "listen"}

    for route in (str(game_id), "active", f"{game_id}/state"):
        assert (await api.get(route)).json()["daily_chapter_length"] == "listen"
    assert (await api.post(f"{game_id}/save")).status_code == 200
    session_store.remove(game_id, 1)
    loaded = (await api.get("active")).json()
    assert loaded["daily_chapter_length"] == "listen"
    assert loaded["player_state"]["daily_chapter_length"] == "listen"
    assert (await api.patch(f"{game_id}/settings", json={"constraint_level": "master"})).is_success
    session_store.remove(game_id, 1)
    loaded = (await api.get(str(game_id))).json()
    assert loaded["constraint_level"] == "master" and loaded["daily_chapter_length"] == "listen"
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "standard"})).is_success
    session_store.remove(game_id, 1)
    loaded = (await api.get(str(game_id))).json()
    assert loaded["daily_chapter_length"] == "standard"
    assert "daily_chapter_length" not in loaded["player_state"]
    with SessionLocal() as db:
        assert db.get(Game, game_id).initial_state == initial


@pytest.mark.parametrize("held", ["game", "loop", "sqlite_writer", "sqlite_reader"])
async def test_busy_length_patch_finishes_before_unlock_and_never_writes_late(api, held):
    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen", "constraint_level": "master"}
    engine = SessionLocal.kw["bind"]
    with engine.connect() as conn:
        normal_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    lock = {
        "game": _get_game_state_lock(game_id),
        "loop": loop._daily_mutation_lock,
    }.get(held)
    with lock if lock else engine.connect() as owner:
        if held == "sqlite_writer":
            owner.exec_driver_sql("BEGIN IMMEDIATE")
        elif held == "sqlite_reader":
            owner.exec_driver_sql("BEGIN")
            owner.exec_driver_sql("SELECT game_id FROM games").all()
        request = asyncio.create_task(api.patch(url, json=changes))
        done, _ = await asyncio.wait([request], timeout=1.5)
    response = await request
    assert done and response.status_code == 409, response.text
    assert response.json()["detail"]["retryable"] is True
    assert loop.player_state.daily_chapter_length == "standard" and loop.quality_level == "expert"
    with SessionLocal() as db:
        assert db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == normal_timeout
        game = db.get(Game, game_id)
        assert game.constraint_level == "expert" and "daily_chapter_length" not in game.initial_state
    assert (await api.patch(url, json=changes)).is_success
    assert loop.player_state.daily_chapter_length == "listen" and loop.quality_level == "master"


@pytest.mark.parametrize("language,daily,enabled", [
    ("en", True, True), ("zh", False, True), ("zh", True, False),
])
async def test_unsupported_length_is_rejected_atomically(api, language, daily, enabled):
    set_feature("daily_timeline_v2", daily)
    set_feature("daily_listening_length", enabled)
    created = await start(api, language)
    game_id = created["game_id"]
    denied = await api.patch(f"{game_id}/settings", json={
        "daily_chapter_length": "listen", "constraint_level": "master",
    })
    assert denied.status_code == 422
    assert created["daily_chapter_length"] is None
    loaded = (await api.get(str(game_id))).json()
    assert loaded["daily_chapter_length"] is None and loaded["constraint_level"] == "expert"
    assert (await api.patch(f"{game_id}/settings", json={"constraint_level": "fast"})).is_success


async def test_switch_is_per_game_and_survives_disabling_then_reenabling(api):
    game_id = (await start(api))["game_id"]
    other_id = (await start(api))["game_id"]
    url = f"{game_id}/settings"
    setting = {"daily_chapter_length": "listen"}
    assert (await api.patch(url, json={"daily_chapter_length": "long"})).status_code == 422
    denied = await api.patch(url, json=setting, headers={"Authorization": f"Bearer {create_token(2)}"})
    assert denied.status_code == 404
    assert (await api.patch(url, json=setting)).is_success
    assert (await api.get(str(other_id))).json()["daily_chapter_length"] == "standard"
    set_feature("daily_listening_length", False)
    disabled = (await api.get(str(game_id))).json()
    assert disabled["daily_chapter_length"] is None
    assert "daily_chapter_length" not in disabled["player_state"]
    assert (await api.post(f"{game_id}/save")).is_success
    session_store.remove(game_id, 1)
    set_feature("daily_listening_length", True)
    assert (await api.get(str(game_id))).json()["daily_chapter_length"] == "listen"


@pytest.mark.parametrize("before,after", [("standard", "listen"), ("listen", "standard")])
async def test_preview_and_rewind_keep_current_game_setting(api, before, after):
    game_id = (await start(api))["game_id"]
    url = f"{game_id}/settings"
    assert (await api.patch(url, json={"daily_chapter_length": before})).is_success
    assert (await api.post(f"{game_id}/save-point")).is_success
    with SessionLocal() as db:
        point = db.scalar(select(GameState).where(GameState.is_save_point.is_(True)))
    assert (await api.patch(url, json={"daily_chapter_length": after})).is_success
    preview = await api.get(f"load-save-point/{point.state_id}")
    assert preview.json()["daily_chapter_length"] == after
    assert (await api.patch(url, json={"daily_chapter_length": before})).status_code == 409
    confirmed = await api.post(f"{game_id}/confirm-save-point", headers={"If-Match": preview.headers["etag"]})
    assert confirmed.status_code == 200
    session_store.remove(game_id, 1)
    assert (await api.get(str(game_id))).json()["daily_chapter_length"] == after
    with SessionLocal() as db:
        assert db.get(GameState, point.state_id).state_json == point.state_json


@pytest.mark.parametrize("live", [True, False])
async def test_only_real_length_changes_invalidate_prefetch_and_keep_chapter_and_choice(api, live):
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository

    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    # No recommendation, so refresh can invalidate without starting a generation job.
    chapter = GameEvent(
        event_id="tea", revision=2, story_date="2001-06-08", event_description="林青推开窗。",
        options=[{"text": "拜师", "effects": {}}, {"text": "看茶", "effects": {}}],
    )
    loop.current_event = chapter
    state = loop.player_state
    state.current_event_data = chapter.model_dump()
    state.day_history = [{"day_index": 0, "choice": "采茶"}]
    assert get_game_db().save_game_progress(game_id, state)
    with SessionLocal.begin() as db:
        stored = db.scalar(select(GameState.state_json))
        repo = DailyRecommendedPrefetchRepository(db)
        task = repo.enqueue(
            game_id=game_id, user_id=1, event_id="tea", revision=2,
            day_index=0, option_index=0, state_fingerprint="tea",
        )
        task_id = task.prefetch_id
        token = repo.claim(task_id)
        assert token
    if not live:
        session_store.remove(game_id, 1)
    set_feature("daily_recommended_prefetch", True)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "standard"})).is_success
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).lease_token == token
    engine = SessionLocal.kw["bind"]
    observed = []
    with closing(sqlite3.connect(engine.url.database, timeout=0, check_same_thread=False)) as other:
        def compete_for_invalidation(connection, cursor, statement, params, context, many):
            if not observed and statement.startswith("UPDATE daily_recommended_prefetches"):
                visible = other.execute(
                    "SELECT json_extract(initial_state, '$.daily_chapter_length') FROM games WHERE game_id=?",
                    (game_id,),
                ).fetchone()[0]
                try:
                    other.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                observed.append((visible, other.in_transaction))

        event.listen(engine, "before_cursor_execute", compete_for_invalidation)
        try:
            request = asyncio.create_task(api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"}))
            done, _ = await asyncio.wait([request], timeout=1.5)
        finally:
            event.remove(engine, "before_cursor_execute", compete_for_invalidation)
            other.rollback()
        response = await request
    assert done and response.is_success, (observed, response.text)
    assert observed == [(None, False)]
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"
        assert not DailyRecommendedPrefetchRepository(db).mark_story_ready(
            task_id, token, chapter.model_dump(mode="json"),
        )
        assert db.scalars(select(GameState.state_json)).all() == [stored]
    loaded = get_game_db().load_saved_game(game_id, 1)
    assert loaded["daily_chapter_length"] == "listen"
    assert loaded["current_event_data"] == chapter.model_dump()
    assert loaded["day_history"] == [{"day_index": 0, "choice": "采茶"}]


@pytest.mark.parametrize("pool_timeout", [0.25, 30])
async def test_full_connection_pool_refuses_length_patch_without_any_late_write(api, pool_timeout):
    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    normal = SessionLocal.kw["bind"]
    limited = create_engine(normal.url, pool_size=1, max_overflow=0, pool_timeout=pool_timeout)
    SessionLocal.configure(bind=limited)
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen", "constraint_level": "master"}
    returned = Event()
    checkins = []

    def record_return(connection, record):
        checkins.append(record)
        if len(checkins) == 2:
            returned.set()

    event.listen(limited, "checkin", record_return)
    try:
        with limited.connect():
            request = asyncio.create_task(api.patch(url, json=changes))
            done, _ = await asyncio.wait([request], timeout=1.5)
        response = await request
        assert done and response.status_code == 409, response.text
        assert response.json()["detail"]["retryable"] is True
        if pool_timeout == 30:
            # The previous holder and then the late worker both return their checkout.
            assert await asyncio.to_thread(returned.wait, 2)
        with SessionLocal() as db:
            game = db.get(Game, game_id)
            assert game.constraint_level == "expert" and "daily_chapter_length" not in game.initial_state
        assert loop.player_state.daily_chapter_length == "standard" and loop.quality_level == "expert"
        assert (await api.patch(url, json=changes)).is_success
        assert limited.pool.checkedout() == 0
    finally:
        event.remove(limited, "checkin", record_return)
        SessionLocal.configure(bind=normal)
        limited.dispose()


async def test_timed_out_length_writes_leave_other_worker_threads_available(api):
    game_id = (await start(api))["game_id"]
    normal = SessionLocal.kw["bind"]
    limited = create_engine(normal.url, pool_size=1, max_overflow=0, pool_timeout=30)
    SessionLocal.configure(bind=limited)
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen"}

    async def burst():
        # The private event loop drains even cancelled workers before returning.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=4))
        with limited.connect():
            attempts = await asyncio.gather(*(api.patch(url, json=changes) for _ in range(8)))
            assert all(response.status_code == 409 for response in attempts)
            # Existing workers are still waiting on the saturated pool. Give
            # unrelated work a free connection to the very same SQLite file.
            SessionLocal.configure(bind=normal)
            probe = asyncio.create_task(asyncio.to_thread(monotonic))
            quality = asyncio.create_task(api.patch(url, json={"constraint_level": "fast"}))
            retry = asyncio.create_task(api.patch(url, json=changes))
            ready, _ = await asyncio.wait({probe, quality, retry}, timeout=0.5)
        await asyncio.gather(probe, quality, retry)
        assert probe in ready, "timed-out requests exhausted the shared worker pool"
        assert quality in ready and quality.result().is_success
        assert retry in ready and retry.result().status_code == 409

    try:
        await asyncio.to_thread(asyncio.run, burst())
        assert limited.pool.checkedout() == 0
        with SessionLocal() as db:
            game = db.get(Game, game_id)
            assert game.constraint_level == "fast" and "daily_chapter_length" not in game.initial_state
        assert (await api.patch(url, json=changes)).is_success
    finally:
        SessionLocal.configure(bind=normal)
        limited.dispose()


async def test_checkout_does_not_authorize_a_late_settings_transaction(api):
    from src.api.routers.gameplay.sse_helpers import _game_state_locks_guard

    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    engine = SessionLocal.kw["bind"]
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen"}
    returned = Event()

    def record_return(connection, record):
        returned.set()

    event.listen(engine, "checkin", record_return)
    try:
        # Pause after checkout but before the game, session and loop checks.
        with _game_state_locks_guard:
            request = asyncio.create_task(api.patch(url, json=changes))
            done, _ = await asyncio.wait([request], timeout=1.5)
            checked_out = engine.pool.checkedout()
        response = await request
        assert done and response.status_code == 409 and checked_out == 1
        assert await asyncio.to_thread(returned.wait, 2)
    finally:
        event.remove(engine, "checkin", record_return)
    assert loop.player_state.daily_chapter_length == "standard"
    with SessionLocal() as db:
        assert "daily_chapter_length" not in db.get(Game, game_id).initial_state
    assert (await api.patch(url, json=changes)).is_success


async def test_unrelated_retirement_cannot_delay_settings_or_hold_the_game_lock(api):
    from src.api.services.generation_snapshot import story_commit_owner

    game_id = (await start(api))["game_id"]
    other = (await start(api))["game_id"]
    owner = session_store.get(other, 1)
    loop = session_store.get(game_id, 1).game_loop
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen"}
    pool = SessionLocal.kw["bind"].pool
    with story_commit_owner(owner.game_loop, owner, other):
        retirement = asyncio.create_task(asyncio.to_thread(session_store.remove, other, 1))
        async with asyncio.timeout(2):
            while not session_store._lock.locked():
                await asyncio.sleep(0)
        request = asyncio.create_task(api.patch(url, json=changes))
        done, _ = await asyncio.wait([request], timeout=1.5)
        locked = _get_game_state_lock(game_id).locked()
        checked_out = pool.checkedout()
    assert await retirement
    response = await request
    assert done and response.status_code == 409, (locked, checked_out, response.text)
    assert response.json()["detail"]["retryable"]
    assert not locked and checked_out == 0
    assert loop.player_state.daily_chapter_length == "standard"
    with SessionLocal() as db:
        assert "daily_chapter_length" not in db.get(Game, game_id).initial_state
    assert (await api.patch(url, json=changes)).is_success


@pytest.mark.parametrize("period", [False, True])
async def test_busy_expired_owner_does_not_block_registry_or_allow_a_late_write(api, period):
    game_id = (await start(api))["game_id"]
    owner = session_store.get(game_id, 1)
    owner.last_access = 0
    url = f"{game_id}/settings"
    changes = {"daily_chapter_length": "listen"}
    with owner.game_loop._period_commit_lock if period else owner.commit_lock:
        request = asyncio.create_task(api.patch(url, json=changes))
        done, _ = await asyncio.wait([request], timeout=1.5)
        locked = session_store._lock.locked()
    response = await request
    assert done and response.status_code == 409, (locked, response.text)
    assert not locked and not owner.retired
    with SessionLocal() as db:
        assert "daily_chapter_length" not in db.get(Game, game_id).initial_state
    assert (await api.patch(url, json=changes)).is_success
    assert owner.retired


def tea_chapter():
    return GameEvent(
        event_id="tea", revision=1, story_date="2001-06-08", event_description="林青推开窗。",
        options=[
            {"text": label, "transition_text": label, "effects": {"mood": 1}, "likely_choice": i == 0}
            for i, label in enumerate(("去采茶", "去赶集", "去拜师"))
        ],
    )


async def test_length_response_does_not_wait_for_optional_prefetch_rebuild(api):
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool

    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    loop.current_event = tea_chapter()
    loop.player_state.current_event_data = loop.current_event.model_dump()
    assert get_game_db().save_game_progress(game_id, loop.player_state)
    set_feature("daily_recommended_prefetch", True)
    set_feature("daily_recommended_tts_prefetch", False)
    engine = SessionLocal.kw["bind"]
    # Refuse the speculative insert after release so no model work can start.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER refuse_rebuild BEFORE INSERT ON daily_recommended_prefetches "
            "BEGIN SELECT RAISE(ABORT, 'prefetch unavailable'); END"
        )
    rebuilding = Event()
    release = Event()

    def hold_rebuild(connection, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO daily_recommended_prefetches"):
            rebuilding.set()
            assert release.wait(timeout=5)

    event.listen(engine, "before_cursor_execute", hold_rebuild)
    try:
        request = asyncio.create_task(api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"}))
        assert await asyncio.to_thread(rebuilding.wait, 2)
        done, _ = await asyncio.wait([request], timeout=1.5)
    finally:
        release.set()
        await asyncio.to_thread(shutdown_sse_thread_pool, wait=True)
        event.remove(engine, "before_cursor_execute", hold_rebuild)
    response = await request
    assert done and response.is_success
    assert get_game_db().load_game_state(game_id)["daily_chapter_length"] == "listen"
    assert loop.player_state.daily_chapter_length == "listen"


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("before,after", [
    ("standard", "listen"), ("listen", "standard"), ("listen", "listen"),
])
async def test_generation_only_publishes_for_the_current_length(api, replace, before, after):
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    db = get_game_db()
    if replace:
        loop.current_event = tea_chapter()
        loop.player_state.current_event_data = loop.current_event.model_dump()
        assert db.save_game_progress(game_id, loop.player_state)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": before})).is_success
    snapshot = GenerationSnapshot.start(loop, game_id, session)
    candidate = tea_chapter()
    candidate.revision = 2 if replace else 1
    candidate.event_description = "新稿里，林青正在焙茶。"
    candidate.published_chapter_length = "listen" if before == "listen" else None
    snapshot.draft.current_event = candidate
    snapshot.draft.player_state.current_event_data = candidate.model_dump()
    # A separate worker can change the setting even after a pre-save check.
    writes = []
    engine = SessionLocal.kw["bind"]

    def change_before_lock(connection, cursor, statement, parameters, context, executemany):
        if not writes and statement.startswith("UPDATE games SET updated_at = updated_at"):
            with SessionLocal.begin() as writer:
                writes.append(_set_chapter_length(writer.get(Game, game_id), loop.player_state, after))

    event.listen(engine, "before_cursor_execute", change_before_lock)
    try:
        if before == after:
            assert snapshot.save(snapshot.draft.player_state)
        else:
            with pytest.raises(EventGenerationConflict):
                snapshot.save(snapshot.draft.player_state)
    finally:
        event.remove(engine, "before_cursor_execute", change_before_lock)
    assert writes == [before != after]
    saved = db.load_game_state(game_id)
    expected = candidate if before == after else (tea_chapter() if replace else None)
    assert loop.current_event == expected
    assert loop.player_state.current_event_data == saved.get("current_event_data") == (
        expected.model_dump() if expected else None
    )
    assert saved.get("daily_chapter_length", "standard") == after


async def test_edit_of_published_prose_keeps_its_length_and_the_new_preference(api):
    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    original = tea_chapter()
    original.published_chapter_length = "listen"
    loop.current_event = original
    loop.player_state.current_event_data = original.model_dump()
    db = get_game_db()
    url = f"{game_id}/settings"
    assert (await api.patch(url, json={"daily_chapter_length": "listen"})).is_success
    assert db.save_game_progress(game_id, loop.player_state)
    edit = loop.player_state.model_copy(deep=True)
    edit.current_event_data = dict(original.model_dump(), revision=2, event_description="林青推开木窗。")
    assert (await api.patch(url, json={"daily_chapter_length": "standard"})).is_success
    assert db.save_game_progress(game_id, edit, expected_event=original)
    saved = db.load_game_state(game_id)
    assert saved["current_event_data"] == edit.current_event_data
    assert saved["current_event_data"]["published_chapter_length"] == "listen"
    assert "daily_chapter_length" not in saved


@pytest.mark.parametrize("before,after", [("standard", "listen"), ("listen", "standard")])
@pytest.mark.parametrize("switch", ["before_empty", "before_copy", "after_empty", "after_snapshot", "rewind"])
async def test_published_options_remain_recoverable_after_length_change(api, before, after, switch):
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    url = f"{game_id}/settings"
    assert (await api.patch(url, json={"daily_chapter_length": before})).is_success
    original = tea_chapter()
    original.published_chapter_length = "listen" if before == "listen" else None
    loop.current_event = original
    loop.player_state.current_event_data = original.model_dump()
    assert get_game_db().save_game_progress(game_id, loop.player_state)
    if switch == "rewind":
        set_feature("protect_narrative_candidates", True)
        point = get_game_db().create_save_point(game_id, 1, loop.player_state)
        preview = await api.get(f"load-save-point/{point}")
        confirmed = await api.post(f"{game_id}/confirm-save-point", headers={"If-Match": preview.headers["etag"]})
        assert confirmed.is_success
        session = session_store.get(game_id, 1)
        loop = session.game_loop
        assert loop.player_state.save_branch
    if switch == "before_empty":
        assert (await api.patch(url, json={"daily_chapter_length": after})).is_success
    loop.current_event = RecoverableGameEvent(**dict(original.model_dump(), options=[]))
    loop.player_state.current_event_data = loop.current_event.model_dump()
    assert get_game_db().save_game_progress(game_id, loop.player_state)
    if switch in ("before_copy", "after_empty", "rewind"):
        assert (await api.patch(url, json={"daily_chapter_length": after})).is_success
    if switch in ("before_empty", "before_copy", "rewind"):
        assert (await api.post(f"{game_id}/save-point")).is_success
    snapshot = GenerationSnapshot.start(loop, game_id, session)
    if switch == "after_snapshot":
        assert (await api.patch(url, json={"daily_chapter_length": after})).is_success
    assert snapshot.restore_daily_choices() == original
    saved = get_game_db().load_saved_game(game_id, 1)
    assert saved.get("daily_chapter_length", "standard") == loop.player_state.daily_chapter_length == after
    assert saved["current_event_data"] == original.model_dump()


@pytest.mark.parametrize("field,value", [
    ("event_id", "another"), ("revision", 2), ("event_description", "另一篇正文。"),
    ("published_chapter_length", "listen"), ("revision", True),
    ("options", [{"text": "仅余一个选择", "effects": {}}]),
])
async def test_length_change_cannot_hide_a_different_intermediate_chapter(api, field, value):
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    db = get_game_db()
    original = tea_chapter().model_dump()
    loop.player_state.current_event_data = original
    assert db.save_game_progress(game_id, loop.player_state)
    empty = dict(original, options=[])
    loop.player_state.current_event_data = {**empty, field: value}
    assert db.save_game_progress(game_id, loop.player_state)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    loop.player_state.current_event_data = empty
    loop.current_event = RecoverableGameEvent(**empty)
    assert db.create_save_point(game_id, 1, loop.player_state)
    source = db.load_game_state(game_id)
    snapshot = GenerationSnapshot.start(loop, game_id, session)
    with pytest.raises(StoryGenerationFailure):
        snapshot.restore_daily_choices()
    assert db.load_game_state(game_id) == source
    assert not loop.current_event.options


async def test_stale_loop_and_late_save_inherit_current_preference(api):
    from src.game.game_loop import GameLoop

    game_id = (await start(api))["game_id"]
    db = get_game_db()
    stale = GameLoop(language="zh", quality_level="expert")
    stale.load_game(db.load_saved_game(game_id, 1), resume_workers=False)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    assert db.save_game_progress(game_id, stale.player_state.model_copy(deep=True))
    assert db.load_game_state(game_id)["daily_chapter_length"] == "listen"
    session_store.put(game_id, stale, user_id=1, language="zh")
    draft = GenerationSnapshot.start(stale, game_id, session_store.get(game_id, 1)).draft
    assert draft.player_state.to_dict()["daily_chapter_length"] == "listen"
    assert (await api.get(str(game_id))).json()["daily_chapter_length"] == "listen"


async def test_changed_preference_is_seen_by_an_existing_reader_without_reloading_the_story(api):
    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    state = loop.player_state
    with SessionLocal.begin() as db:
        # A separate database writer persists the same game setting.
        game = db.get(Game, game_id)
        game.initial_state = {**game.initial_state, "daily_chapter_length": "listen"}
    assert (await api.get(f"{game_id}/state")).json()["daily_chapter_length"] == "listen"
    assert loop.player_state is state and state.to_dict()["daily_chapter_length"] == "listen"


async def test_refused_write_leaves_length_and_quality_unchanged(api):
    from sqlalchemy.exc import IntegrityError

    game_id = (await start(api))["game_id"]
    loop = session_store.get(game_id, 1).game_loop
    engine = SessionLocal.kw["bind"]
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER refuse_length BEFORE UPDATE OF initial_state ON games "
            "BEGIN SELECT RAISE(ABORT, 'length refused'); END"
        )
    with pytest.raises(IntegrityError, match="length refused"):
        await api.patch(f"{game_id}/settings", json={
            "daily_chapter_length": "listen", "constraint_level": "master",
        })
    assert loop.quality_level == "expert" and "daily_chapter_length" not in loop.player_state.to_dict()
    with SessionLocal() as db:
        game = db.get(Game, game_id)
        assert game.constraint_level == "expert" and "daily_chapter_length" not in game.initial_state


async def test_first_migration_accepts_a_preference_before_the_first_daily_snapshot(api):
    set_feature("daily_timeline_v2", False)
    created = await start(api)
    game_id = created["game_id"]
    assert created["daily_chapter_length"] is None
    session_store.remove(game_id, 1)
    set_feature("daily_timeline_v2", True)
    response = await api.patch(f"{game_id}/settings", json={
        "daily_chapter_length": "listen", "constraint_level": "fast",
    })
    assert response.is_success
    loaded = (await api.get(str(game_id))).json()
    assert loaded["timeline"]["version"] == 2
    assert loaded["daily_chapter_length"] == "listen" and loaded["constraint_level"] == "fast"
    assert (await api.post(f"{game_id}/save")).is_success
    session_store.remove(game_id, 1)
    assert (await api.get(str(game_id))).json()["daily_chapter_length"] == "listen"


async def test_late_manual_save_and_newer_setting_do_not_overwrite_each_other(api):
    game_id = (await start(api))["game_id"]
    old = session_store.get(game_id, 1).game_loop.player_state.model_copy(deep=True)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    point_id = get_game_db().create_save_point(game_id, 1, old)
    with SessionLocal() as db:
        assert db.get(GameState, point_id).state_json["daily_chapter_length"] == "listen"
    preview = await api.get(f"load-save-point/{point_id}")
    with SessionLocal.begin() as db:
        game = db.get(Game, game_id)
        initial = dict(game.initial_state)
        initial.pop("daily_chapter_length")
        game.initial_state = initial
    response = await api.post(f"{game_id}/confirm-save-point", headers={"If-Match": preview.headers["etag"]})
    assert response.status_code == 409
    assert "daily_chapter_length" not in get_game_db().load_saved_game(game_id, 1)
