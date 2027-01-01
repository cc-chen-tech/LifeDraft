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
from tests.story_snapshot_fixture import append_conflicting_weekly_snapshot
from tests.test_generation_snapshot_contract import client, snapshots
from tests.test_generation_snapshot_contract import db_engine  # noqa: F401
from tests.test_story_commit_boundaries import refuse_write

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


EN_ORIGINAL = "Mara reached the tower.\r\n\r\nA bell rang below."
EN_OPTIONS = [
    {"text": "Visit the guard", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "Examine the coast", "effects": {"energy": -1}},
    {"text": "Read the letter", "effects": {"knowledge": 1}},
]
EN_GENERATION = (
    (
        "Mara studied the road from the tower. The watchman traced the winding path down to the "
        "wharf, his finger resting on the spot where two carts had vanished in the fog.\n\n"
        "She unrolled a damp letter. The captain had given a different account of the crossing. "
        "Somewhere below them a horse stamped twice against the boards. She folded the letter "
        "and hurried down to the gate.",
        "stop",
    ),
    GENERATION[1],
    (json.dumps({"options": EN_OPTIONS}), "stop"),
)


@pytest.fixture
def provider(monkeypatch, request):
    from config.settings import settings

    generation = getattr(request, "param", GENERATION)
    requests, entered, release = [], Event(), Event()
    release.set()

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(requests)
            requests.append(self.path)
            entered.set()
            assert release.wait(10)
            text, reason = (
                generation(request) if callable(generation) else generation[index % len(generation)]
            )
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
def game_session(daily, *, current=True, language="zh", first_day=False, revision=3):
    user, game = _create_owned_fixture(language=language, constraint_level="expert")
    name = "于谦" if language == "zh" else "Mara"
    state = PlayerState(
        player_name=name,
        age=25,
        life_vision="核实边关情况" if language == "zh" else "Inspect the coastal road",
        character_settings={
            "name": name,
            "era": {"year": 1421, "era_description": "明永乐十九年"},
            "age": {"age": 25},
            "relationships": {"key_people": []},
        },
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(
            start_date="1421-04-11" if first_day else "1421-04-10",
            day_index=0 if first_day else 1,
        )
    if current:
        state.current_event_data = GameEvent(
            event_description=ORIGINAL if language == "zh" else EN_ORIGINAL,
            options=OPTIONS if language == "zh" else EN_OPTIONS,
            event_id="tower",
            revision=revision,
            story_date="1421-04-11" if daily else "",
        ).model_dump()
    assert get_game_db().save_game_progress(game, state)
    loops = []

    def reload_session():
        session_store.remove(game, user)
        loop = GameLoop(
            language=language, ai_generator=EventGenerator(use_cache=False), quality_level="expert"
        )
        loops.append(loop)
        loop.load_game(get_game_db().load_saved_game(game, user))
        return session_store.put(game, loop, user_id=user, language=language)

    try:
        reload_session()
        yield game, user, reload_session
    finally:
        session_store.remove(game, user)
        for loop in loops:
            loop.shutdown()
            loop.ai_generator.ai_client.require_openai_client().close()


async def regenerate(api, game, operation, *, stream=True, cursor=None, source=None):
    headers = {"X-Operation-ID": operation} if operation else {}
    if source is not None:
        headers["X-Story-Source-SHA256"] = source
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
            if daily:
                assert get_game_db().save_game_progress(game, old)
            else:
                append_conflicting_weekly_snapshot(game, old)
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
                if daily:
                    assert database.save_game_progress(game, loaded.player_state)
                else:
                    append_conflicting_weekly_snapshot(game, loaded.player_state)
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
    from src.game.story_edit import story_source_digest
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
                source = story_source_digest(restored.current_event, saved[-1]["save_branch"])
                next_event = completed(await regenerate(api, game, new, source=source))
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


# Also exercised by the browser's real HTTP transport in storySnapshotRecovery.test.ts.
ORIGINAL_SOURCES = {
    ("zh", True): "48824c7a610fc43ff7f2e6314048a83cd273eac55da37f6dfda1c8af6108d947",
    ("zh", False): "810caacfd1644277b945a56a0e5d4017abe1393624655415c5c85a6058358059",
    ("en", True): "0be3e366584dc78e63df1a551524ef11edec1243b3b7cb69125d3f6037bb3222",
    ("en", False): "f210a51804a4215263a83228c5f4f630504d8d182bf85bc2b907b6d19e43fb5d",
}


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "language,provider", [("zh", GENERATION), ("en", EN_GENERATION)], indirect=["provider"]
)
async def test_new_action_from_stale_tab_cannot_regenerate_another_tabs_revision(
    provider, language, daily, stream
):
    requests, _, _ = provider
    source = ORIGINAL_SOURCES[language, daily]
    operation = str(uuid4())
    with game_session(daily, language=language) as (game, user, reload_session):
        async with client(user) as stale_tab, client(user) as current_tab:
            path = f"/api/games/{game}"
            first = (await stale_tab.get(path)).json()["current_event"]
            assert first == (await current_tab.get(path)).json()["current_event"]
            assert first["revision"] == 3
            second = completed(
                await regenerate(current_tab, game, operation, source=source, stream=not stream)
            )
            assert second["revision"] == 4 and len(requests) == 3
            assert ("木窗" if language == "zh" else "Mara studied") in second["event_description"]
            before = snapshots(game)
            stale(await regenerate(stale_tab, game, str(uuid4()), source=source, stream=stream))
            assert snapshots(game) == before and len(requests) == 3
            reload_session()
            # A committed receipt wins over its now-outdated source precondition.
            assert completed(
                await regenerate(current_tab, game, operation, source=source, stream=stream)
            ) == second
            assert completed(await regenerate(current_tab, game, operation, source=source, cursor=-1)) == second
            assert (await stale_tab.get(path)).json()["current_event"] == second
            # A separate ordinary read/reconnect must still serve the current version.
            headers = {"Last-Event-ID": "0", "X-Operation-ID": str(uuid4())}
            assert completed(await stale_tab.get(f"{path}/event", headers=headers)) == second
            assert (await stale_tab.post(f"{path}/event-sync")).json() == second
            assert snapshots(game) == before and len(requests) == 3


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("field", ["story", "choices"])
async def test_source_covers_the_saved_content_even_without_an_operation_id(provider, daily, field):
    requests, _, _ = provider
    source = ORIGINAL_SOURCES["zh", daily]
    with game_session(daily) as (game, user, reload_session):
        loop = session_store.get(game, user).game_loop
        variant = loop.player_state.model_copy(deep=True)
        if field == "story":
            variant.current_event_data["event_description"] += "\r\n一封新的信送到了。"
        else:
            variant.current_event_data["options"].reverse()
        if daily:
            assert get_game_db().save_game_progress(game, variant)
        else:
            append_conflicting_weekly_snapshot(game, variant)
        reload_session()
        before = snapshots(game)
        async with client(user) as api:
            stale(await regenerate(api, game, None, source=source))
            stale(await regenerate(api, game, str(uuid4()), stream=False, source=source))
        assert not requests and snapshots(game) == before


@pytest.mark.parametrize("stream", [True, False])
async def test_source_header_is_checked_for_duplicates_and_allowed_through_cors(provider, stream):
    requests, _, _ = provider
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            url = f"/api/games/{game}/regenerate" + ("-stream" if stream else "")
            name = "X-Story-Source-SHA256"
            response = await api.options(url, headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET" if stream else "POST",
                "Access-Control-Request-Headers": f"{name}, X-Operation-ID, Last-Event-ID",
            })
            assert response.status_code == 200
            for values in [[""], ["z" * 64], ["a" * 65], ["b" * 64, "c" * 64]]:
                headers = [(name, value) for value in values]
                result = (
                    await api.get(url, headers=headers)
                    if stream
                    else await api.post(url, headers=headers, json={})
                )
                assert result.status_code == 400
        assert not requests


def test_source_digest_matches_browser_for_validated_effects_and_exact_unicode():
    from src.game.story_edit import story_source_digest

    event = GameEvent(
        event_id="b🦊",
        revision=3,
        story_date="1421-04-11",
        event_description="  书信\r\n\n🌫️ The key.  ",
        options=[
            {
                "text": "留守",
                "likely_choice": True,
                "effects": {
                    "relationships": {"\ue000": 4, "🔑": 3, "2": -1, "1": 1, "12": 2},
                    "mood": 1,
                    "energy": 1.5,  # Not a playable effect. GameEvent drops it before delivery.
                },
            },
            {"text": "Go.", "transition_text": "", "effects": {}},
        ],
    )
    assert "energy" not in event.options[0].effects
    assert story_source_digest(event) == "5e520761407f3ebb8a6b7ed609e552a68b1b150145d9430e8137e21b1a8d5840"
    assert story_source_digest(event, "abcd" * 8) == "ee59caca3edc373941375b929dbba31c18fe7a35a88c41ad189ffe652e4252e1"


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_rewind_rejects_a_new_action_from_a_tab_showing_the_identical_story(
    provider, daily, stream
):
    from src.game.story_edit import story_source_digest
    from tests.story_snapshot_fixture import install_newer

    requests, _, _ = provider
    with game_session(daily) as (game, user, reload_session):
        url = f"/api/games/{game}"
        async with client(user) as tab, client(user) as other:
            original = (await tab.get(url)).json()
            loop = session_store.get(game, user).game_loop
            source = ORIGINAL_SOURCES["zh", daily]
            assert story_source_digest(loop.current_event) == source
            point = get_game_db().create_save_point(game, user, loop.player_state)
            install_newer(game, loop)
            preview = await other.get(f"/api/games/load-save-point/{point}")
            restored = session_store.get(game, user).game_loop
            try:
                confirm = await other.post(
                    f"{url}/confirm-save-point", headers={"If-Match": preview.headers["etag"]}
                )
                assert confirm.status_code == 200 and confirm.json()["success"]
                current = (await other.get(url)).json()
                branch = current["player_state"]["save_branch"]
                assert current["current_event"] == original["current_event"]
                assert branch and original["player_state"].get("save_branch") != branch
                before = snapshots(game)
                stale(await regenerate(tab, game, str(uuid4()), stream=stream, source=source))
                for identity in (None, str(uuid4())):
                    stale(await regenerate(tab, game, identity, stream=stream))
                    stale(await regenerate(tab, game, identity, stream=stream, cursor=-1))
                assert snapshots(game) == before and not requests

                digest = story_source_digest(restored.current_event, branch)
                operation = str(uuid4())
                accepted = completed(await regenerate(
                    other, game, operation, stream=stream, source=digest
                ))
                assert accepted["revision"] == 4
                reload_session()
                assert completed(await regenerate(
                    other, game, operation, cursor=-1, source=digest
                )) == accepted
                assert len(requests) == 3
                # Only the committed operation survives a lost source header and a cold reload.
                saved = snapshots(game)
                session_store.remove(game, user)
                assert completed(await regenerate(other, game, operation, stream=stream)) == accepted
                stale(await regenerate(other, game, str(uuid4()), stream=stream))
                assert snapshots(game) == saved and len(requests) == 3
            finally:
                restored.shutdown()


async def test_source_cannot_authorize_generation_if_the_chapter_has_disappeared(provider):
    requests, _, _ = provider
    with game_session(True, current=False) as (game, user, _):
        original = snapshots(game)
        async with client(user) as api:
            stale(await regenerate(api, game, str(uuid4()), source=ORIGINAL_SOURCES["zh", True]))
            assert not requests and snapshots(game) == original
            event = completed(await api.get(f"/api/games/{game}/event"))
            assert event["event_description"] == PROSE and len(requests) == 3


async def test_wrong_source_cannot_join_inflight_regeneration_even_with_the_same_id(provider):
    requests, entered, release = provider
    with game_session(True) as (game, user, _):
        async with client(user) as api:
            op = str(uuid4())
            source = ORIGINAL_SOURCES["zh", True]
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, op, source=source))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                stale(await asyncio.wait_for(regenerate(api, game, op, source="0" * 64, cursor=-1), 3))
                assert len(requests) == 1
            finally:
                release.set()
            assert completed(await pending)["revision"] == 4 and len(requests) == 3


@pytest.mark.parametrize("daily", [True, False])
async def test_receipt_replays_are_subscriber_waits_without_another_generation(provider, daily):
    import io
    import logging
    from config.logging_config import JsonLogFormatter
    from tests.test_generation_snapshot_contract import before_provider_reply, install_newer

    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(JsonLogFormatter())
    logger = logging.getLogger("story.delivery")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    requests, entered, release = provider
    try:
        with game_session(daily) as (game, user, reload_session):
            op = str(uuid4())
            async with client(user) as api:
                source = ORIGINAL_SOURCES["zh", daily]
                release.clear()
                pending = asyncio.create_task(regenerate(api, game, op, source=source))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    stale(await regenerate(api, game, str(uuid4()), cursor=-1))
                finally:
                    release.set()
                first = completed(await pending)
                reload_session()
                assert completed(await regenerate(api, game, op, stream=False)) == first
                assert completed(await regenerate(api, game, op, cursor=-1)) == first
                stale(await regenerate(api, game, str(uuid4()), source=source))
                assert len(requests) == 3
                loop = session_store.get(game, user).game_loop
                with before_provider_reply(loop, lambda: install_newer(game, loop)):
                    stale(await regenerate(api, game, str(uuid4()), stream=False))
                assert len(requests) == 6
        records = [json.loads(line) for line in sink.getvalue().splitlines()]
        jobs = [r for r in records if r["event"] == "story_delivery"]
        assert [(job["outcome"], job["calls"]) for job in jobs] == [("delivered", 3), ("failed", 3)]
        waits = [r for r in records if r["event"] == "story_wait"]
        conflict, *waits = waits
        assert (conflict["source"], conflict["outcome"]) == ("unresolved", "failed")
        assert [r["source"] for r in waits[:3]] == ["generated", "replayed", "replayed"]
        assert [r["outcome"] for r in waits[3:]] == ["failed", "failed"]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        handler.close()


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize(
    "language,provider,retained",
    [
        (
            "zh",
            (("于谦拿出智能手机拍照。\n\n门外响起一阵脚步声，他起身去看。", "stop"),),
            "已保留原章节和选项",
        ),
        (
            "en",
            (("Mara went up to the gate.\n\nClick End Turn to continue.", "stop"),),
            "original chapter and choices",
        ),
    ],
    indirect=["provider"],
    ids=["zh", "en"],
)
async def test_safe_opening_only_fills_a_missing_day(provider, current, stream, language, retained):
    requests, _, _ = provider
    op = str(uuid4())
    with game_session(True, current=current, language=language, first_day=True) as session:
        game, user, reload_session = session
        loop = reload_session().game_loop
        before = snapshots(game)
        original = loop.current_event.model_copy(deep=True) if current else None
        async with client(user) as api:
            result = await regenerate(api, game, op, stream=stream)
            calls = len(requests)
            assert calls > 0
            if current:
                assert snapshots(game) == before
                assert loop.current_event == original
                if stream:
                    assert "event: error" in result.text and "RETRY_EXHAUSTED" in result.text
                    assert "event: story" not in result.text and "event: complete" not in result.text
                else:
                    assert result.status_code == 503
                assert retained in result.text
                assert reload_session().game_loop.current_event == original
                stale(await regenerate(api, game, op, stream=not stream))
                assert snapshots(game) == before
            else:
                event = completed(result)
                assert event["delivery_notice"]["code"] == "SAFE_FIRST_DAY_FALLBACK"
                assert snapshots(game)[-1]["current_event_data"] == event
                assert reload_session().game_loop.current_event.model_dump() == event
                assert completed(await regenerate(api, game, op, stream=not stream)) == event
            assert len(requests) == calls


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("changed", ["body", "choice"])
@pytest.mark.parametrize("provider", [(("于谦拿出智能手机拍照。", "stop"),)], indirect=True)
async def test_retention_requires_the_original_content_even_without_a_source_header(
    provider, stream, changed
):
    requests, entered, release = provider
    with game_session(True, first_day=True) as (game, user, reload_session):
        loop = reload_session().game_loop
        async with client(user) as api:
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, str(uuid4()), stream=stream))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                updated = loop.current_event.model_copy(deep=True)
                if changed == "body":
                    updated.event_description = "城楼外有人赶来报信。"
                else:
                    updated.options[0].text = "暂时关闭城门"
                state = loop.player_state.model_copy(deep=True)
                state.current_event_data = updated.model_dump()
                assert get_game_db().save_game_progress(game, state)
                loop.player_state = state
                loop.current_event = updated
                before = snapshots(game)
            finally:
                release.set()
            response = await pending
        stale(response)
        assert "已保留" not in response.text and requests
        assert snapshots(game) == before


@pytest.mark.parametrize("stream", [True, False])
async def test_model_can_still_replace_the_first_day(provider, stream):
    with game_session(True, first_day=True) as (game, user, reload_session):
        async with client(user) as api:
            event = completed(await regenerate(api, game, str(uuid4()), stream=stream))
        assert event["event_description"] == PROSE and event["revision"] == 4
        assert reload_session().game_loop.current_event.model_dump() == event


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("provider", [(("于谦拿出智能手机拍照。", "stop"),)], indirect=True)
@pytest.mark.parametrize("first_day", [True, False])
async def test_retained_day_must_still_be_the_current_version(provider, stream, first_day):
    from tests.story_snapshot_fixture import install_newer

    requests, entered, release = provider
    with game_session(True, first_day=first_day) as (game, user, reload_session):
        loop = reload_session().game_loop
        async with client(user) as api:
            release.clear()
            pending = asyncio.create_task(regenerate(api, game, str(uuid4()), stream=stream))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                newer = install_newer(game, loop)
            finally:
                release.set()
            result = await pending
        stale(result)
        assert "已保留" not in result.text and requests
        assert snapshots(game)[-1]["current_event_data"] == newer


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("first_day", [True, False])
@pytest.mark.parametrize("menu", ["empty", "one", "blank"])
@pytest.mark.parametrize(
    "valid,provider",
    [(False, (("于谦拿出智能手机拍照。", "stop"),)), (True, GENERATION)],
    indirect=["provider"],
)
async def test_daily_replacement_preserves_a_saved_story_with_partial_choices(
    provider, stream, first_day, menu, valid
):
    from src.ai.models import StoryDeliveryNotice
    from src.game.story_edit import story_source_digest

    requests, _, _ = provider
    with game_session(True, first_day=first_day) as (game, user, reload_session):
        loop = reload_session().game_loop
        saved = loop.current_event.model_dump()
        saved["delivery_notice"] = StoryDeliveryNotice(
            summary="先前提示", reason="已经展示", attempts_used=1,
        ).model_dump()
        if menu == "blank":
            saved["options"][1]["text"] = " "
        else:
            saved["options"] = saved["options"][:1] if menu == "one" else []
        loop.player_state.current_event_data = saved
        assert get_game_db().save_game_progress(game, loop.player_state)
        restored = reload_session().game_loop
        async with client(user) as api:
            visible = (await api.get(f"/api/games/{game}")).json()["current_event"]
            assert visible["event_description"] == ORIGINAL and not requests
            source = story_source_digest(restored.current_event)
            before = snapshots(game)
            op = str(uuid4())
            result = await regenerate(api, game, op, stream=stream, source=source)
            calls = len(requests)
            assert calls > 0
            if valid:
                event = completed(result)
                assert event["event_description"] == PROSE
                assert event["event_id"] == saved["event_id"] and event["revision"] == 4
                assert reload_session().game_loop.current_event.model_dump() == event
                replay = await regenerate(api, game, op, stream=not stream, source=source)
                assert completed(replay) == event
            else:
                assert snapshots(game) == before
                assert "已保留原章节" in result.text
                if stream:
                    assert "event: story" not in result.text and "event: complete" not in result.text
                else:
                    assert result.status_code == 503
                assert visible == restored.current_event.model_dump() == saved
                assert reload_session().game_loop.current_event.model_dump() == saved
                stale(await regenerate(api, game, op, stream=not stream, source=source))
                assert snapshots(game) == before
            assert len(requests) == calls


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("first_day", [True, False])
@pytest.mark.parametrize("damage", ["missing", "null", "malformed"])
async def test_corrupt_current_menu_blocks_explicit_regeneration_before_writing_a_marker(
    provider, stream, first_day, damage
):
    with game_session(True, first_day=first_day) as (game, user, reload_session):
        loop = reload_session().game_loop
        saved = loop.current_event.model_dump()
        if damage == "missing":
            del saved["options"]
        else:
            saved["options"] = None if damage == "null" else ["broken"]
        loop.player_state.current_event_data = saved
        assert get_game_db().save_game_progress(game, loop.player_state)
        reload_session()
        async with client(user) as api:
            visible = (await api.get(f"/api/games/{game}")).json()["current_event"]
            assert visible["event_description"] == ORIGINAL
            before = snapshots(game)
            stale(await regenerate(api, game, str(uuid4()), stream=stream))
            assert snapshots(game) == before and not provider[0]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("first_day", [True, False])
@pytest.mark.parametrize("phase", ["failed", "generating", "result", "summary"])
async def test_pending_saved_day_cannot_become_a_new_story_on_regeneration(
    provider, stream, first_day, phase
):
    with game_session(True, first_day=first_day) as (game, user, reload_session):
        loop = reload_session().game_loop
        saved = loop.current_event.model_dump()
        saved["options"] = []
        loop.player_state.current_event_data = saved
        loop.player_state.resume_view = {"phase": phase, "error": "上次操作中断"}
        assert get_game_db().save_game_progress(game, loop.player_state)
        reload_session()
        async with client(user) as api:
            visible = (await api.get(f"/api/games/{game}")).json()["current_event"]
            assert visible["event_description"] == ORIGINAL
            before = snapshots(game)
            stale(await regenerate(api, game, str(uuid4()), stream=stream))
            assert snapshots(game) == before and not provider[0]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("first_day", [True, False])
@pytest.mark.parametrize(
    "damage", ["missing", "broken", "empty_legacy", "failed", "unverified"],
)
async def test_refresh_must_not_overwrite_a_saved_day_without_verified_choices(
    provider, stream, first_day, damage
):
    language = "zh" if first_day else "en"
    with game_session(True, first_day=first_day, language=language) as (game, user, reload_session):
        loop = reload_session().game_loop
        saved = loop.current_event.model_dump()
        saved["options"] = []
        if damage == "missing":
            del saved["options"]
        elif damage == "broken":
            saved["options"] = ["broken"]
        elif damage == "empty_legacy":
            del saved["delivery_notice"]
        elif damage == "failed":
            loop.player_state.resume_view = {"phase": "failed", "error": "旧错误"}
        # A canonical empty menu without an exact previously published set is not repairable.
        loop.player_state.current_event_data = saved
        assert get_game_db().save_game_progress(game, loop.player_state)
        reload_session()
        async with client(user) as api:
            before = snapshots(game)
            path = f"/api/games/{game}/event"
            response = await api.get(path) if stream else await api.post(path + "-sync")
            assert not provider[0] and snapshots(game) == before
            hint = "存档列表" if first_day else "save list"
            if stream:
                assert "event: story" not in response.text and "event: complete" not in response.text
                error = json.loads(response.text.split("event: error\ndata: ")[1].splitlines()[0])
                assert error["code"] == "INVALID_STORY_STRUCTURE" and error["retryable"] is False
                assert error["attempts_used"] == 0 and hint in error["summary"]
            else:
                assert response.status_code == (503 if damage == "unverified" else 409)
                assert hint in response.json()["detail"]
            assert saved["event_description"] not in response.text and "旧错误" not in response.text
            assert reload_session().game_loop.player_state.current_event_data == saved


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "language,provider,code",
    [
        ("en", (("Mara opened the gate. Click End Turn to continue.", "stop"),), "RETRY_EXHAUSTED"),
        ("zh", (("", "stop"),), "EMPTY_OUTPUT"),
        ("zh", (("于谦突然听到窗外有人说", "length"),), "RETRY_EXHAUSTED"),
    ],
    indirect=["provider"],
    ids=["instruction", "empty", "truncated"],
)
async def test_failed_day_replacement_reports_the_unchanged_saved_chapter(
    provider, stream, language, code
):
    with game_session(True, language=language) as (game, user, reload_session):
        original = reload_session().game_loop.current_event.model_dump()
        before = snapshots(game)
        async with client(user) as api:
            response = await regenerate(api, game, str(uuid4()), stream=stream)
        assert provider[0] and snapshots(game) == before
        assert reload_session().game_loop.current_event.model_dump() == original
        assert ("original chapter" if language == "en" else "已保留原章节") in response.text
        if stream:
            assert "event: story" not in response.text and "event: complete" not in response.text
            error = json.loads(response.text.split("event: error\ndata: ")[1].splitlines()[0])
            assert error["code"] == code and error["attempts_used"] > 0
            assert error["retained_current"] is True and error["retryable"] is True
        else:
            assert response.status_code == 503


@pytest.mark.parametrize("provider", [GENERATION + (("于谦拿出智能手机拍照。", "stop"),) * 4], indirect=True)
@pytest.mark.parametrize("signed", [True, False])
async def test_delayed_failure_cannot_claim_unchanged_choices_after_same_version_restore(
    provider, signed
):
    from src.api.routers.gameplay.sse_helpers import stream_regenerate, wait_for_event_generation
    from src.api.services.regeneration_receipts import regeneration_digest
    from src.game.story_edit import story_source_digest

    with game_session(True, current=False) as (game, user, reload_session):
        loop = reload_session().game_loop
        async with client(user) as api:
            original = await api.post(f"/api/games/{game}/event-sync")
        assert original.status_code == 200 and len(provider[0]) == 3
        saved = original.json()
        loop.player_state.current_event_data = {**saved, "options": []}
        assert get_game_db().save_game_progress(game, loop.player_state)
        session = reload_session()
        loop = session.game_loop
        assert loop.current_event.options == []
        before = snapshots(game)
        frames = stream_regenerate(
            loop, game, session,
            regeneration_digest=regeneration_digest(str(uuid4()), game, user),
            source_digest=story_source_digest(loop.current_event) if signed else None,
        )
        assert "event: status" in await frames.__anext__()
        failed = await wait_for_event_generation(session.event_generation.current())
        assert failed.status == "failed" and snapshots(game) == before
        assert failed.failure["retained_current"] and len(provider[0]) > 3
        calls = len(provider[0])
        async with client(user) as api:
            restored = await api.post(f"/api/games/{game}/event-sync")
        assert restored.status_code == 200 and restored.json() == saved
        reply = "".join([frame async for frame in frames])
        assert "STALE_EVENT_REVISION" in reply and "已保留" not in reply
        assert len(provider[0]) == calls and snapshots(game)[-1]["current_event_data"] == saved


@pytest.mark.parametrize(
    "language,provider", [("zh", GENERATION), ("en", EN_GENERATION)], indirect=["provider"]
)
@pytest.mark.parametrize("entry", ["event", "event-sync", "regenerate-stream", "reload", "rewind"])
async def test_daily_resume_ignores_the_completed_weekly_slot(
    language, provider, entry, monkeypatch
):
    """A settled Sunday maps to history, never Monday's pending story."""
    from src.game.daily_timeline import migrate_legacy_state

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    old = (
        "于谦走到驿站门前，天色还早。院中几匹驿马蹭着木栏，老驿丞正把铜铃系在马鞍上。"
        "他把来信交给老驿丞，请他按原路送回去。昨夜雨水沿着瓦片流到地面，湿透了院墙边的草席。"
        "他捡起一截被踩断的树枝，拨开积水中的落叶，目送那匹马跑出了院门。"
        if language == "zh" else
        "Mara found the old inn before sunrise. A messenger was waiting by the gate. "
        "She handed him the sealed papers and watched him ride out across the fields."
    )
    expected = PROSE if language == "zh" else EN_GENERATION[0][0]
    with game_session(False, current=False, language=language) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.week, state.current_round = 0, 2
        state.round_history = [{"week": 0, "round": 2, "event_description": old, "choice": "Wait"}]
        state.pending_character_introductions = [{}, {}, {}]
        if entry in ("reload", "regenerate-stream", "rewind"):
            state = PlayerState.from_dict(migrate_legacy_state(state.to_dict()))
            state.current_event_data = GameEvent(
                event_description=ORIGINAL if language == "zh" else EN_ORIGINAL,
                options=OPTIONS if language == "zh" else EN_OPTIONS,
                event_id="monday", revision=4, story_date=state.timeline["current_date"],
            ).model_dump()
        assert get_game_db().save_game_progress(game, state)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        loop = reload_session().game_loop
        assert loop.player_state.timeline["day_index"] == 7
        if entry == "rewind":
            point = get_game_db().create_save_point(game, user, state)
            assert point
            async with client(user) as api:
                preview = await api.get(f"/api/games/load-save-point/{point}")
                assert preview.status_code == 200
                restored = session_store.get(game, user).game_loop
                try:
                    result = await api.post(
                        f"/api/games/{game}/confirm-save-point",
                        headers={"If-Match": preview.headers["etag"]},
                    )
                    assert result.status_code == 200 and result.json()["success"]
                    assert snapshots(game)[-1]["current_event_data"] == state.current_event_data
                    assert preview.json()["current_event"] == state.current_event_data
                    assert provider[0] == []
                finally:
                    restored.shutdown()
            return
        if entry == "reload":
            assert loop.current_event and loop.current_event.event_id == "monday"
            assert provider[0] == []
            return
        async with client(user) as api:
            url = f"/api/games/{game}/{entry}"
            response = await api.post(url, json={}) if entry == "event-sync" else await api.get(url)
        assert response.status_code == 200
        event = response.json() if entry == "event-sync" else completed(response)
        assert event["event_description"] == expected
        assert len(provider[0]) == 3
        assert event["story_date"] == loop.player_state.timeline["current_date"]
        assert snapshots(game)[-1]["day_history"][-1]["event_description"] == old
        assert reload_session().game_loop.current_event.model_dump() == event


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("settled", [False, True])
def test_weekly_slot_still_matters_on_initial_load(provider, monkeypatch, project, settled):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    with game_session(False) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.week, state.current_round = 0, 2
        state.round_history = [{
            "week": 0, "round": 2 if settled else 1,
            "event_description": ORIGINAL, "choice": "守住城门",
        }]
        assert get_game_db().save_game_progress(game, state)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true" if project else "false")
        loop = reload_session().game_loop
        assert bool(loop.player_state.timeline) == project
        if settled:
            assert loop.current_event is None and loop.player_state.current_event_data is None
        else:
            assert loop.current_event.event_id == "tower" and loop.current_event.revision == 3
        assert provider[0] == []


@pytest.mark.parametrize("missing", [None, "week", "current_round"])
async def test_settings_save_cannot_make_a_settled_weekly_action_selectable(
    provider, monkeypatch, missing
):
    from sqlalchemy import select
    from src.database.models import GameState, SessionLocal

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    with game_session(False) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.round_history = [{
            "week": 0, "round": 0, "event_description": ORIGINAL,
            "choice": OPTIONS[0]["text"], "choice_option_index": 0,
        }]
        assert get_game_db().save_game_progress(game, state)
        if missing is not None:
            # Historical JSON omitted fields with their default zero value.
            with SessionLocal.begin() as db:
                row = db.scalar(
                    select(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc())
                )
                row.state_json = {k: v for k, v in row.state_json.items() if k != missing}
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        assert reload_session().game_loop.current_event is None
        async with client(user) as api:
            result = await api.patch(
                f"/api/games/{game}/character-settings",
                json={"character_settings": {"traits": ["镇定"]}},
            )
            assert result.status_code == 200
            loaded = reload_session().game_loop
            assert loaded.current_event is None
            refused = await api.post(
                f"/api/games/{game}/choice-sync",
                json={"event_id": "tower", "revision": 3, "option_index": 1},
            )
            assert refused.status_code in (400, 409)
        saved = snapshots(game)[-1]
        assert saved["timeline"]["day_index"] == 1
        assert saved["current_event_data"] is None
        assert "pending_weekly" not in saved["scene_versions"]
        assert [r["choice_option_index"] for r in saved["day_history"]] == [0]
        assert provider[0] == []


async def test_confirmed_weekly_rewind_advances_past_the_settled_sunday(provider, monkeypatch):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    with game_session(False) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.current_round = 2
        state.round_history = [{
            "week": 0, "round": 2, "event_description": ORIGINAL, "choice": "等待",
        }]
        point = get_game_db().create_save_point(game, user, state)
        assert point
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        async with client(user) as api:
            preview = await api.get(f"/api/games/load-save-point/{point}")
            assert preview.status_code == 200 and preview.json()["current_event"] is None
            restored = session_store.get(game, user).game_loop
            try:
                result = await api.post(
                    f"/api/games/{game}/confirm-save-point",
                    headers={"If-Match": preview.headers["etag"]},
                )
                assert result.status_code == 200 and result.json()["success"]
                saved = snapshots(game)[-1]
                assert saved["timeline"]["day_index"] == 7
                assert "pending_weekly" not in saved["scene_versions"]
                response = await api.post(f"/api/games/{game}/event-sync", json={})
                assert response.status_code == 200
                event = response.json()
                assert event["story_date"] == saved["timeline"]["current_date"]
                assert event["event_description"] == PROSE
                assert reload_session().game_loop.current_event.model_dump() == event
                assert len(provider[0]) == 3
            finally:
                restored.shutdown()


def test_persisted_unmarked_projection_cannot_reopen_the_settled_day(provider):
    with game_session(True) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-11", day_index=0)
        state.round_history = [{
            "week": 0, "round": 0, "event_description": ORIGINAL, "choice": "守住城门",
        }]
        state.day_history = [{
            "day_index": 0, "story_date": "1421-04-11", "legacy_week": 0, "legacy_round": 0,
            "event_description": ORIGINAL, "choice": "守住城门",
        }]
        assert get_game_db().save_game_progress(game, state)
        assert reload_session().game_loop.current_event is None
        assert provider[0] == []


def _completed_weekly_state(game, user, week=0):
    state = session_store.get(game, user).game_loop.player_state
    state.week, state.current_round = week, 2
    state.pending_character_introductions = [{}, {}, {}]
    state.round_history = [{
        "week": week, "round": 2, "event_description": ORIGINAL,
        "choice": "请信使返回", "story_continuation": "信使趁着夜色赶回营地。", "summary": "请信使返回了营地",
    }]
    return state


@pytest.mark.parametrize("entry", ["resume", "summary", "ending"])
async def test_completed_weekly_mirror_does_not_block_reads(provider, monkeypatch, entry):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    with game_session(False) as (game, user, reload_session):
        state = _completed_weekly_state(game, user, week=95 if entry == "ending" else 0)
        assert get_game_db().save_game_progress(game, state)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        before = snapshots(game)
        url = f"/api/games/{game}"
        async with client(user) as api:
            if entry == "resume":
                session_store.remove(game, user)
                refused = await api.post(
                    url + "/choice-sync",
                    json={"event_id": "tower", "revision": 3, "option_index": 1},
                )
                resumed = session_store.get(game, user)
                try:
                    assert refused.status_code in (400, 409)
                    for route in (url, url, url + "/state"):
                        assert (await api.get(route)).status_code == 200
                    assert provider[0] == [] and snapshots(game) == before
                finally:
                    if resumed is not None:
                        resumed.game_loop.shutdown()
            else:
                assert reload_session().game_loop.current_event is None
                if entry == "summary":
                    response = await api.post(url + "/summary", json={"weeks": None})
                else:
                    response = await api.get(url + "/ending")
                assert response.status_code == 200
                assert len(provider[0]) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_completed_weekly_mirror_appearing_during_generation_blocks_commit(
    provider, monkeypatch, stream
):
    from src.api.services.generation_snapshot import _same_chapter

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")
    with game_session(False) as (game, user, reload_session):
        state = _completed_weekly_state(game, user)
        mirror = state.model_copy(deep=True)
        state.current_event_data = None
        assert get_game_db().save_game_progress(game, state)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        reload_session()
        calls, entered, release = provider
        release.clear()
        async with client(user) as api:
            url = f"/api/games/{game}/event"
            task = asyncio.create_task(api.get(url) if stream else api.post(url + "-sync", json={}))
            try:
                assert await asyncio.to_thread(entered.wait, 6)
                head = snapshots(game)[-1]
                mirror.resume_view = head.get("resume_view")
                assert get_game_db().save_game_progress(game, mirror)
                updated = snapshots(game)
                # The materialized day is identical despite a different physical source.
                assert _same_chapter(PlayerState.from_dict(head), PlayerState.from_dict(updated[-1]))
            finally:
                release.set()
                response = await asyncio.wait_for(task, 12)
            stale(response)
            assert calls and snapshots(game) == updated


@pytest.mark.parametrize(
    "language,provider", [("zh", GENERATION), ("en", EN_GENERATION)], indirect=["provider"]
)
@pytest.mark.parametrize("shape", ["list", "string", "structured", "missing"])
async def test_legacy_traits_survive_settings_save_and_cold_daily_generation(
    provider, language, shape
):
    value = "镇定" if language == "zh" else "Steady"
    traits = {
        "list": [value],
        "string": value,
        "structured": {"personality": [value]},
        "missing": None,
    }[shape]
    expected = PROSE if language == "zh" else EN_GENERATION[0][0]
    with game_session(True, current=False, language=language) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        state.pending_character_introductions = [{}, {}, {}]
        assert get_game_db().save_game_progress(game, state)
        async with client(user) as api:
            url = f"/api/games/{game}"
            result = await api.patch(
                url + "/character-settings", json={"character_settings": {"traits": traits}}
            )
            assert result.status_code == 200
            loaded = reload_session().game_loop
            assert loaded.player_state.character_settings["traits"] == traits
            response = await api.post(url + "/event-sync", json={})
            assert response.status_code == 200
            event = response.json()
            assert event["event_description"] == expected
            assert len(event["options"]) == 3 and len(provider[0]) == 3
            restored = reload_session().game_loop
            assert restored.current_event.model_dump() == event
            assert restored.player_state.character_settings["traits"] == traits
