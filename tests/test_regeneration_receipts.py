"""One intentional regeneration across HTTP retries, session turnover and lost replies."""

import asyncio
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from uuid import uuid4

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.generator import EventGenerator
from src.ai.models import GameEvent
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_commit_fixture import GENERATION, OPTIONS, ORIGINAL, PROSE
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.test_generation_snapshot_contract import client, snapshots
from tests.test_generation_snapshot_contract import db_engine  # noqa: F401
from tests.test_story_commit_boundaries import refuse_write

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


@pytest.fixture
def provider(monkeypatch):
    from config.settings import settings

    requests, entered, release = [], Event(), Event()
    release.set()

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(requests)
            requests.append(self.path)
            entered.set()
            assert release.wait(10)
            text, reason = GENERATION[index % len(GENERATION)]
            stream = request.get("stream", False)
            choice = {"index": 0, "finish_reason": reason}
            choice["delta" if stream else "message"] = {"role": "assistant", "content": text}
            payload = json.dumps(
                {
                    "id": "loopback",
                    "model": request["model"],
                    "created": 1,
                    "object": "chat.completion.chunk" if stream else "chat.completion",
                    "choices": [choice],
                }
            )
            body = (f"data: {payload}\n\ndata: [DONE]\n\n" if stream else payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "0")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "loopback-only")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "deepseek-v4-flash")
        monkeypatch.setattr(
            settings, "OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1"
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield requests, entered, release
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)


@contextmanager
def game_session(daily, *, current=True):
    user, game = _create_owned_fixture(language="zh", constraint_level="expert")
    state = PlayerState(
        player_name="于谦",
        age=25,
        life_vision="核实边关情况",
        character_settings={
            "name": "于谦",
            "era": {"year": 1421, "era_description": "明永乐十九年"},
            "age": {"age": 25},
            "relationships": {"key_people": []},
        },
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    if current:
        state.current_event_data = GameEvent(
            event_description=ORIGINAL,
            options=OPTIONS,
            event_id="tower",
            revision=3,
            story_date="1421-04-11" if daily else "",
        ).model_dump()
    assert get_game_db().save_game_progress(game, state)
    loops = []

    def reload_session():
        session_store.remove(game, user)
        loop = GameLoop(
            language="zh", ai_generator=EventGenerator(use_cache=False), quality_level="expert"
        )
        loops.append(loop)
        loop.load_game(get_game_db().load_saved_game(game, user))
        return session_store.put(game, loop, user_id=user, language="zh")

    try:
        reload_session()
        yield game, user, reload_session
    finally:
        session_store.remove(game, user)
        for loop in loops:
            loop.shutdown()
            loop.ai_generator.ai_client.require_openai_client().close()


async def regenerate(api, game, operation, *, stream=True, cursor=None):
    headers = {"X-Operation-ID": operation} if operation else {}
    if cursor is not None:
        headers["Last-Event-ID"] = str(cursor)
    url = f"/api/games/{game}/regenerate"
    if stream:
        return await api.get(f"{url}-stream", headers=headers)
    return await api.post(url, headers=headers, json={"language": "zh"})


def completed(response):
    assert response.status_code == 200
    if response.headers["content-type"].startswith("application/json"):
        return response.json()["event"]
    assert response.text.count("event: complete") == 1
    return json.loads(response.text.split("event: complete\ndata: ")[1].splitlines()[0])


def stale(response):
    if response.headers["content-type"].startswith("application/json"):
        assert response.status_code == 409
    else:
        assert "event: error" in response.text and "STALE_EVENT_REVISION" in response.text
        assert "event: story" not in response.text and "event: complete" not in response.text
    assert "木窗" not in response.text


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_lost_reply_without_cursor_replays_one_commit_across_transports_and_reload(
    provider, daily, stream
):
    requests, _, _ = provider
    op = str(uuid4())
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            first = completed(await regenerate(api, game, op, stream=stream))
            assert first["revision"] == 4 and first["event_description"] == PROSE
            before = snapshots(game)
            assert completed(await regenerate(api, game, op, stream=stream)) == first
            reload_session()
            assert completed(await regenerate(api, game, op, stream=not stream)) == first
            for cursor in (-1, 0):
                replay = await regenerate(api, game, op, cursor=cursor)
                assert completed(replay) == first
                assert ("event: story" in replay.text) is (cursor == -1)
            assert snapshots(game) == before and len(requests) == 3
            newer = completed(await regenerate(api, game, str(uuid4())))
            assert newer["revision"] == 5
            reload_session()
            stale(await regenerate(api, game, op))
            stale(await regenerate(api, game, op, stream=False))
            assert len(requests) == 6 and snapshots(game)[-1]["current_event_data"] == newer


@pytest.mark.parametrize("daily", [True, False])
async def test_operation_cursor_cannot_replay_a_different_operation(provider, daily):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        async with client(user) as api:
            completed(await regenerate(api, game, str(uuid4())))
            before = snapshots(game)
            stale(await regenerate(api, game, str(uuid4()), cursor=-1))
            assert snapshots(game) == before and len(requests) == 3


@pytest.mark.parametrize("daily", [True, False])
async def test_refused_commit_has_no_playable_receipt_or_second_automatic_attempt(provider, daily):
    requests, _, _ = provider
    op = "sse-1788585992844-abc123"
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            before = snapshots(game)
            with refuse_write(game):
                refused = await regenerate(api, game, op)
                assert "event: error" in refused.text and "event: story" not in refused.text
            reload_session()
            stale(await regenerate(api, game, op))
            assert len(requests) == 3 and snapshots(game) == before
            assert completed(await regenerate(api, game, str(uuid4())))["revision"] == 4
            assert len(requests) == 6


@pytest.mark.parametrize("daily", [True, False])
async def test_simultaneous_sync_and_stream_retries_follow_one_in_flight_operation(provider, daily):
    requests, entered, release = provider
    op = str(uuid4())
    with game_session(daily) as (game, user, _):
        async with client(user) as api:
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, op, stream=False))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                retry = asyncio.create_task(regenerate(api, game, op))
                cursor = asyncio.create_task(regenerate(api, game, op, cursor=-1))
                await asyncio.sleep(0.05)
                assert len(requests) == 1
            finally:
                release.set()
            results = [completed(item) for item in await asyncio.gather(pending, retry, cursor)]
            assert results[0] == results[1] == results[2]
            assert len(requests) == 3 and len(snapshots(game)) == 2


@pytest.mark.parametrize("daily", [True, False])
async def test_receipt_is_owned_and_compares_the_branch_and_options_not_only_the_revision(
    provider, daily
):
    requests, _, _ = provider
    op = str(uuid4())
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            first = completed(await regenerate(api, game, op))
            outsider, _ = _create_owned_fixture(language="zh")
            async with client(outsider) as other:
                forbidden = await regenerate(other, game, op)
                assert forbidden.status_code == 404 and PROSE not in forbidden.text
            session = reload_session()
            state = session.game_loop.player_state
            state.established_facts.append({"fact": "城外的道路畅通。"})
            assert get_game_db().save_game_progress(game, state)
            assert completed(await regenerate(api, game, op)) == first
            old = state.model_copy(deep=True)
            if daily:
                state.day_history.append(
                    {"event_id": "earlier", "day_index": 0, "choice_option_index": 1}
                )
            else:
                state.last_round_full_story = "不同的上轮结局。"
            assert get_game_db().save_game_progress(game, state)
            reload_session()
            stale(await regenerate(api, game, op))
            old.current_event_data["options"][0]["text"] = "不同的行动"
            assert get_game_db().save_game_progress(game, old)
            reload_session()
            stale(await regenerate(api, game, op, stream=False))
            assert len(requests) == 3


async def test_regeneration_that_creates_a_missing_day_has_one_playable_receipt(provider):
    requests, _, _ = provider
    with game_session(True, current=False) as (game, user, reload_session):
        async with client(user) as api:
            op = str(uuid4())
            first = completed(await regenerate(api, game, op))
            before = snapshots(game)
            reload_session()
            assert completed(await regenerate(api, game, op, stream=False)) == first
            assert snapshots(game) == before and len(requests) == 3


async def test_legacy_calls_with_only_a_request_id_remain_independent(provider):
    requests, _, _ = provider
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            api.headers["X-Request-ID"] = str(uuid4())
            assert completed(await regenerate(api, game, None))["revision"] == 4
            assert completed(await regenerate(api, game, None, stream=False))["revision"] == 5
            assert len(requests) == 6


@pytest.mark.parametrize("daily", [True, False])
async def test_replaced_session_does_not_redraw_a_pending_request(provider, daily):
    requests, entered, release = provider
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            op = str(uuid4())
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, op))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                stale(await regenerate(api, game, str(uuid4()), cursor=-1))
                reload_session()
                stale(await asyncio.wait_for(regenerate(api, game, op, stream=False), 3))
                assert len(requests) == 1
            finally:
                release.set()
            stale(await pending)
            assert snapshots(game)[-1]["current_event_data"]["revision"] == 3
            stale(await regenerate(api, game, op))
            assert completed(await regenerate(api, game, str(uuid4())))["revision"] == 4
            assert len(requests) == 6


async def test_receipt_write_and_snapshot_roll_back_together(provider):
    from src.database.models import SessionLocal

    engine = SessionLocal.kw["bind"]
    requests, _, _ = provider
    with game_session(True) as (game, user, reload_session):
        with engine.begin() as conn:
            conn.exec_driver_sql("""
                CREATE TRIGGER reject_receipt BEFORE UPDATE ON regeneration_receipts
                WHEN NEW.result_digest IS NOT NULL
                BEGIN SELECT RAISE(ABORT, 'refuse receipt'); END
            """)
        op = str(uuid4())
        async with client(user) as api:
            before = snapshots(game)
            response = await regenerate(api, game, op)
            assert "event: error" in response.text and "event: story" not in response.text
            assert snapshots(game) == before
            reload_session()
            stale(await regenerate(api, game, op, cursor=-1))
            assert snapshots(game) == before and len(requests) == 3


async def test_pending_claim_survives_pruning_and_crash_does_not_block_a_new_action(provider):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from src.api.services.regeneration_receipts import (
        MAX_RECEIPTS,
        fail_receipt,
        regeneration_digest,
        reserve_or_replay,
    )
    from src.database.models import RegenerationReceipt, SessionLocal

    requests, _, _ = provider
    with game_session(True) as (game, user, reload_session):
        op = str(uuid4())
        pending = regeneration_digest(op, game, user)
        crash = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os\n"
                    "from src.api.services.regeneration_receipts import reserve_or_replay\n"
                    f"assert reserve_or_replay({game}, {user}, {pending!r}) is not None\n"
                    "os._exit(47)"
                ),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONPATH": ".", "DATABASE_URL": str(SessionLocal.kw["bind"].url)},
            timeout=20,
            capture_output=True,
        )
        assert crash.returncode == 47, crash.stderr
        for _ in range(MAX_RECEIPTS + 1):
            key = regeneration_digest(str(uuid4()), game, user)
            claim = reserve_or_replay(game, user, key)
            assert claim is not None
            fail_receipt(claim)
        reload_session()
        async with client(user) as api:
            stale(await regenerate(api, game, op))
            assert not requests
            assert completed(await regenerate(api, game, str(uuid4())))["revision"] == 4
        with SessionLocal() as db:
            assert db.query(RegenerationReceipt).count() == MAX_RECEIPTS
            assert (
                db.query(RegenerationReceipt)
                .filter_by(operation_digest=pending)
                .one()
                .pending_until
            )


async def test_startup_upgrades_existing_sqlite_and_deletion_removes_only_opaque_receipts(
    provider, monkeypatch
):
    from sqlalchemy import inspect, text

    from src.database import add_performance_indexes, models

    engine = models.SessionLocal.kw["bind"]
    with game_session(True) as (game, user, _):
        before = snapshots(game)
        models.RegenerationReceipt.__table__.drop(engine)
        monkeypatch.setattr(models, "engine", engine)
        monkeypatch.setattr(add_performance_indexes, "engine", engine)
        models.init_db()
        models.init_db()
        assert snapshots(game) == before
        fk = inspect(engine).get_foreign_keys("regeneration_receipts")
        assert fk[0]["referred_table"] == "games" and fk[0]["options"]["ondelete"] == "CASCADE"
        op = str(uuid4())
        async with client(user) as api:
            completed(await regenerate(api, game, op))
        with engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM regeneration_receipts")).one()._mapping
            assert len(row["operation_digest"]) == len(row["result_digest"]) == 64
            assert all(value not in str(row) for value in (op, ORIGINAL, PROSE, "tower"))
            assert op not in json.dumps(snapshots(game))
        assert get_game_db().delete_saved_game(game, user)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM regeneration_receipts")).scalar() == 0


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("identified", [True, False])
async def test_rewound_branch_reusing_the_same_event_and_revision_cannot_revive_old_receipt(
    provider, daily, identified
):
    requests, _, _ = provider
    old, new = str(uuid4()), str(uuid4()) if identified else None
    with game_session(daily) as (game, user, reload_session):
        database = get_game_db()
        session = session_store.get(game, user)
        point = database.create_save_point(game, user, session.game_loop.player_state)
        async with client(user) as api:
            first = completed(await regenerate(api, game, old))
            before = snapshots(game)
            read = await api.get(f"/api/games/load-save-point/{point}")
            assert read.status_code == 200 and read.json()["current_event"]["revision"] == 3
            loaded = session_store.get(game, user).game_loop
            try:
                stale(await regenerate(api, game, old))
                assert snapshots(game) == before and len(requests) == 3
                # Simulate a later explicit save on the selected older branch.
                assert database.save_game_progress(game, loaded.player_state)
            finally:
                loaded.shutdown()
            reload_session()
            second = completed(await regenerate(api, game, new))
            assert first == second
            stale(await regenerate(api, game, old, cursor=-1))
            if identified:
                assert completed(await regenerate(api, game, new)) == second
            assert len(requests) == 6


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("reopen", [True, False])
async def test_confirming_same_result_on_another_branch_retires_old_operation(provider, daily, reopen):
    from src.database.models import RegenerationReceipt, SessionLocal
    from tests.story_snapshot_fixture import install_newer

    requests, _, _ = provider
    old, new = str(uuid4()), str(uuid4())
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            answer = completed(await regenerate(api, game, old))
            loop = session_store.get(game, user).game_loop
            point = get_game_db().create_save_point(game, user, loop.player_state)
            install_newer(game, loop)
            preview = await api.get(f"/api/games/load-save-point/{point}")
            restored = session_store.get(game, user).game_loop
            try:
                assert preview.status_code == 200 and preview.json()["current_event"] == answer
                confirmation = await api.post(
                    f"/api/games/{game}/confirm-save-point",
                    headers={"If-Match": preview.headers["etag"]},
                )
                assert confirmation.status_code == 200 and confirmation.json()["success"]
                saved = snapshots(game)
                assert saved[-1]["save_branch"] and saved[-1]["current_event_data"] == answer
                if reopen:
                    reload_session()
                stale(await regenerate(api, game, old, stream=False))
                stale(await regenerate(api, game, old, cursor=-1))
                assert snapshots(game) == saved and len(requests) == 3
                with SessionLocal() as db:
                    assert db.query(RegenerationReceipt).one().result_digest is None
                next_event = completed(await regenerate(api, game, new))
                assert next_event["revision"] == answer["revision"] + 1
                assert completed(await regenerate(api, game, new, stream=False)) == next_event
                assert len(requests) == 6
            finally:
                restored.shutdown()


@pytest.mark.parametrize("daily", [True, False])
async def test_failed_confirmation_preserves_the_original_receipt(provider, daily):
    requests, _, _ = provider
    operation = str(uuid4())
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            answer = completed(await regenerate(api, game, operation))
            point = get_game_db().create_save_point(
                game, user, session_store.get(game, user).game_loop.player_state
            )
            saved = snapshots(game)
            preview = await api.get(f"/api/games/load-save-point/{point}")
            pending = session_store.get(game, user).game_loop
            try:
                with refuse_write(game):
                    refused = await api.post(
                        f"/api/games/{game}/confirm-save-point",
                        headers={"If-Match": preview.headers["etag"]},
                    )
                assert refused.status_code == 503
            finally:
                pending.shutdown()
            reload_session()
            assert completed(await regenerate(api, game, operation, cursor=-1)) == answer
            assert snapshots(game) == saved and len(requests) == 3


@pytest.mark.parametrize("daily", [True, False])
async def test_rewind_by_a_legacy_writer_fences_receipts_and_late_regeneration(provider, daily):
    from src.database.save_point_repository import SavePointRepository

    requests, entered, release = provider
    old, pending = str(uuid4()), str(uuid4())
    with game_session(daily) as (game, user, reload_session):
        async with client(user) as api:
            answer = completed(await regenerate(api, game, old))
            database = get_game_db()
            point = database.create_save_point(
                game, user, session_store.get(game, user).game_loop.player_state
            )
            entered.clear()
            release.clear()
            late = asyncio.create_task(regenerate(api, game, pending))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                # A rolling deployment can confirm via an older service without receipt cleanup.
                source, data = SavePointRepository().select_save_point(point, user)
                assert database.save_game_progress(game, PlayerState.from_dict(data), restore=source)
                restored = snapshots(game)
                assert restored[-1]["save_branch"] and restored[-1]["current_event_data"] == answer
            finally:
                release.set()
            stale(await late)
            reload_session()
            stale(await regenerate(api, game, pending))
            stale(await regenerate(api, game, old, cursor=0))
            assert snapshots(game) == restored and len(requests) == 6


async def test_many_failed_actions_cannot_evict_the_last_successful_receipt(provider):
    from src.api.services.regeneration_receipts import (
        MAX_RECEIPTS,
        fail_receipt,
        regeneration_digest,
        reserve_or_replay,
    )

    requests, _, _ = provider
    with game_session(True) as (game, user, reload_session):
        async with client(user) as api:
            original = str(uuid4())
            first = completed(await regenerate(api, game, original))
            for _ in range(MAX_RECEIPTS):
                key = regeneration_digest(str(uuid4()), game, user)
                claim = reserve_or_replay(game, user, key)
                assert claim is not None
                fail_receipt(claim)
            reload_session()
            assert completed(await regenerate(api, game, original)) == first and len(requests) == 3


async def test_expired_worker_cannot_publish_prose_or_damage_a_successor(provider):
    from src.database.models import SessionLocal

    requests, entered, release = provider
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            op = str(uuid4())
            original = snapshots(game)
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, op))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                with SessionLocal.kw["bind"].begin() as db:
                    db.exec_driver_sql(
                        "UPDATE regeneration_receipts SET pending_until = '2000-01-01 00:00:00'"
                    )
            finally:
                release.set()
            stale(await pending)
            stale(await regenerate(api, game, op, stream=False))
            assert snapshots(game) == original and len(requests) == 3
            assert completed(await regenerate(api, game, str(uuid4())))["revision"] == 4


async def test_capacity_exhausted_by_abandoned_workers_recovers_with_a_new_action(provider):
    from src.api.services.regeneration_receipts import (
        MAX_RECEIPTS,
        regeneration_digest,
        reserve_or_replay,
    )
    from src.database.models import RegenerationReceipt, SessionLocal

    requests, _, _ = provider
    with game_session(True) as (game, user, _):
        for _ in range(MAX_RECEIPTS):
            reserve_or_replay(game, user, regeneration_digest(str(uuid4()), game, user))
        async with client(user) as api:
            stale(await regenerate(api, game, str(uuid4())))
            assert not requests
            with SessionLocal.kw["bind"].begin() as db:
                db.exec_driver_sql(
                    "UPDATE regeneration_receipts SET pending_until = '2000-01-01 00:00:00'"
                )
            assert completed(await regenerate(api, game, str(uuid4())))["revision"] == 4
            assert len(requests) == 3
        with SessionLocal() as session:
            assert session.query(RegenerationReceipt).count() == MAX_RECEIPTS


def test_heartbeat_renews_only_the_current_claim_and_old_worker_cannot_close_next_one(provider):
    import time
    from datetime import datetime, timedelta

    from src.api.services.regeneration_receipts import (
        MAX_RECEIPTS,
        fail_receipt,
        keep_reservation,
        publish_receipt,
        regeneration_digest,
        reserve_or_replay,
    )
    from src.database.models import RegenerationReceipt, SessionLocal
    from src.database.state_repository import StaleGameState

    with game_session(True) as (game, user, _):

        def reserve():
            key = regeneration_digest(str(uuid4()), game, user)
            receipt = reserve_or_replay(game, user, key)
            assert receipt is not None
            return receipt

        for _ in range(MAX_RECEIPTS - 1):
            reserve()
        old = reserve()
        with SessionLocal.begin() as db:
            db.get(RegenerationReceipt, old).pending_until = datetime.utcnow() + timedelta(
                seconds=10
            )
        with keep_reservation(old, interval=0.01):
            deadline = time.monotonic() + 3
            while True:
                with SessionLocal() as db:
                    expiry = db.get(RegenerationReceipt, old).pending_until
                    if expiry > datetime.utcnow() + timedelta(minutes=1):
                        break
                assert time.monotonic() < deadline
                time.sleep(0.01)
            with pytest.raises(StaleGameState):
                reserve()
        with SessionLocal.begin() as db:
            db.get(RegenerationReceipt, old).pending_until = datetime(2000, 1, 1)
        new = reserve()
        assert new != old
        fail_receipt(old)
        with SessionLocal.begin() as db:
            state = session_store.get(game, user).game_loop.player_state
            with pytest.raises(StaleGameState):
                publish_receipt(db, game, old, state)
            assert db.get(RegenerationReceipt, new).pending_until is not None


@pytest.mark.parametrize("stream", [True, False])
async def test_invalid_explicit_operation_ids_are_rejected_before_any_provider_work(
    provider, stream
):
    requests, _, _ = provider
    with game_session(True) as (game, user, _):
        original = snapshots(game)
        async with client(user) as api:
            url = f"/api/games/{game}/regenerate"
            for values in (["invalid token"], ["x" * 129], [""], ["   "], ["one", "two"]):
                headers = [("X-Operation-ID", item) for item in values]
                result = (
                    await api.get(f"{url}-stream", headers=headers)
                    if stream
                    else await api.post(url, headers=headers, json={"language": "zh"})
                )
                assert result.status_code == 400
                assert result.json() == {"detail": "Invalid X-Operation-ID"}
            assert requests == [] and snapshots(game) == original
            op = str(uuid4())
            first = completed(await regenerate(api, game, f"  {op}  ", stream=stream))
            assert completed(await regenerate(api, game, op, stream=not stream)) == first
            assert len(requests) == 3
