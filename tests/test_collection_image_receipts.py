"""Exercise durable receipts with a real SQLite save and loopback image SDK."""

import asyncio
import base64
import json
import os
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from config.settings import Settings, settings
from scripts.model_smoke import _create_owned_fixture
from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES, _image_cache
from src.ai.image_prompt_builder import DeepSeekPromptEnhancer
from src.api.deps import create_token
from src.api.main import app
from src.api.session_store import session_store
from src.database.models import Base, CollectionImageJob, Image, SessionLocal
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.image_storage import ImageStorageService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


_IMAGE_REQUESTS = pytest.StashKey[dict]()


@pytest.fixture
def slow_models(tmp_path, request):
    # Inspect only a synthetic file match, never retain the provider payload.
    image_requests = request.node.stash[_IMAGE_REQUESTS] = {"expected": "", "matches": []}
    started, release, expired = Event(), Event(), Event()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, content_type, body):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.respond("image/png", _LOCAL_E2E_IMAGE_BYTES)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/chat/completions":
                text = '{"hair":"short"}'
                payload = {
                    "id": "local",
                    "object": "chat.completion",
                    "model": "local",
                    "created": 1,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": text},
                        }
                    ],
                }
            elif self.path in {"/v1/image_generation", "/v1/images/generations", "/v1/images/edits"}:
                expected = image_requests["expected"]
                image_requests["matches"].append(bool(expected and expected in json.dumps(body)))
                if not started.is_set():
                    started.set()
                    if not release.wait(5):
                        expired.set()
                if self.path == "/v1/image_generation":
                    payload = {
                        "data": {"image_urls": [url + "/image.png"]},
                        "base_resp": {"status_code": 0},
                    }
                elif body.get("response_format") == "b64_json":
                    encoded = base64.b64encode(_LOCAL_E2E_IMAGE_BYTES).decode("ascii")
                    payload = {"data": [{"b64_json": encoded}]}
                elif body.get("response_format") == "url":
                    payload = {"data": [{"url": url + "/image.png"}]}
                else:
                    self.send_error(400)
                    return
            else:
                self.send_error(404)
                return
            self.respond("application/json", json.dumps(payload).encode())

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        engine = create_engine(
            f"sqlite:///{tmp_path / 'reader.db'}", pool_size=1, max_overflow=0, pool_timeout=1
        )
        Base.metadata.create_all(engine)
        previous = SessionLocal.kw["bind"]
        SessionLocal.configure(bind=engine)
        config = {
            "IMAGE_API_KEY": "loopback",
            "IMAGE_API_BASE_URL": url,
            "SCENE_ANALYZER_API_KEY": "loopback",
            "SCENE_ANALYZER_BASE_URL": url,
            "OPENAI_API_KEY": "loopback",
            "OPENAI_BASE_URL": url,
            "IMAGE_STORAGE_TYPE": "local",
            "IMAGE_LOCAL_PATH": tmp_path,
        }
        if hasattr(request, "param"):
            config["IMAGE_EDIT_MODELS"] = request.param
        # ImageClient reads class methods. Text generation and storage use the singleton.
        old = {key: getattr(Settings, key) for key in config}
        overrides = {key: vars(settings).pop(key) for key in config if key in vars(settings)}
        for key, value in config.items():
            setattr(Settings, key, value)
        local = {"MINIMAX_E2E_LOCAL_IMAGE": "0", "no_proxy": "127.0.0.1"}
        env = {k: os.environ.get(k) for k in local}
        os.environ.update(local)
        cached = dict(_image_cache)
        _image_cache.clear()
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield started, release, expired
        finally:
            release.set()
            server.shutdown()
            thread.join(2)
            for key, value in old.items():
                setattr(Settings, key, value)
            vars(settings).update(overrides)
            for key, previous_value in env.items():
                if previous_value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous_value
            _image_cache.clear()
            _image_cache.update(cached)
            key = ("loopback", url, settings.SCENE_ANALYZER_MODEL)
            with DeepSeekPromptEnhancer._clients_lock:
                analyzer = DeepSeekPromptEnhancer._clients.pop(key, None)
            if analyzer is not None:
                analyzer.client.close()
            SessionLocal.configure(bind=previous)
            engine.dispose()


@contextmanager
def reader():
    user_id, game = _create_owned_fixture(language="zh")
    loop = GameLoop(language="zh")
    loop.game_id = game
    loop.player_state = PlayerState(player_name="陆明", age=27)
    loop.player_state.characters["友人"] = {"name": "友人", "affinity": 65}
    loop.player_state.items["木盒"] = {"name": "木盒", "description": "木盒"}
    loop.player_state.landmarks["古桥"] = {"name": "古桥", "description": "古桥"}
    assert get_game_db().save_game_progress(game, loop.player_state)
    session_store.put(game, loop, user_id=user_id, language="zh")
    try:
        yield game, user_id, {"Authorization": f"Bearer {create_token(user_id)}"}
    finally:
        session_store.remove(game, user_id)
        loop.shutdown()
        loop.ai_generator.ai_client.client.close()


def seed_image(game, entity, name):
    location, storage = ImageStorageService().save_image(_LOCAL_E2E_IMAGE_BYTES, game, entity, name)
    prefix = "npc" if entity == "character" else entity
    with SessionLocal.begin() as db:
        image = Image(
            game_id=game,
            image_type=entity,
            entity_key=f"{prefix}_{name}",
            entity_name=name,
            prompt_text="source",
            storage_path=location,
            storage_type=storage,
            is_active=True,
        )
        db.add(image)
        db.flush()
        return image.image_id


def asgi(headers):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


def headers():
    return {"Prefer": "respond-async", "X-Operation-ID": uuid4().hex}


def wait_cancelled(job_id):
    # An old receipt can no longer be read from the current branch.
    # Check the worker's actual terminal state on a separate connection.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with SessionLocal() as db:
            job = db.get(CollectionImageJob, job_id)
            if job.status not in ("queued", "running"):
                assert job.status == "cancelled" and job.image_id is None
                return
        time.sleep(0.025)
    pytest.fail("superseded image was not cancelled")


async def result(client, base, job_id):
    async with asyncio.timeout(5):
        while True:
            response = await client.get(f"{base}/image-jobs/{job_id}")
            assert response.status_code == 200
            job = response.json()
            if job["status"] not in ("queued", "running"):
                return job
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("case", ["own", "same_owner", "foreign", "missing"])
@pytest.mark.parametrize("kind,name", [
    pytest.param("character", "陆明", id="player"),
    pytest.param("character", "友人", id="npc"),
    pytest.param("item", "木盒", id="item"),
])
async def test_redraw_only_sends_a_readable_owned_reference(
    slow_models, request, mode, case, kind, name
):
    from src.database.models import Game, PortraitSelection

    image_requests = request.node.stash[_IMAGE_REQUESTS]
    slow_models[1].set()
    with reader() as (game, uid, auth), reader() as (other, other_uid, other_auth):
        assert other != game and other_uid != uid
        current = seed_image(game, kind, name)
        shared = case in ("same_owner", "foreign")
        reference = seed_image(other, kind, name) if shared else current
        storage = ImageStorageService()
        with SessionLocal.begin() as db:
            row = db.get(Image, current)
            if name == "陆明":
                row.entity_key = "player_main"
                db.add(PortraitSelection(game_id=game, image_id=current, is_user_selected=True))
            source = db.get(Image, reference)
            if case == "same_owner":
                db.get(Game, other).user_id = uid
            if shared:
                # Simulate a stale path after a save was copied. The original
                # file cannot account for the bytes observed by the receiver.
                storage.get_full_path(row.storage_path).unlink()
                row.storage_path = source.storage_path
            path = storage.get_full_path(source.storage_path)
            url = storage.get_image_url(source.storage_path, source.storage_type)
        image_requests["expected"] = base64.b64encode(path.read_bytes()).decode("ascii")
        if case == "missing":
            path.unlink()
        if case == "foreign":
            async with asgi(other_auth) as owner:
                assert (await owner.get(url)).status_code == 200

        allowed = case in ("own", "same_owner")
        base = f"/api/collection/{game}"
        async with asgi(auth) as api:
            assert (await api.get(url)).status_code == (200 if allowed else 404)
            response = await api.post(
                f"{base}/{kind}s/{name}/regenerate-image",
                headers=headers() if mode == "async" else {},
                json={"feedback": "换成蓝色"},
            )
            if response.status_code == 202:
                job = await result(api, base, response.json()["data"]["job_id"])
                success = job["status"] == "succeeded"
                if not success:
                    assert job["status"] in ("failed", "cancelled") and not job.get("image_id")
            else:
                success = response.status_code == 200
                if not success:
                    assert response.status_code in (403, 404, 409, 422)
        assert image_requests["matches"] == ([True] if allowed else [])
        assert success == allowed
        with SessionLocal() as db:
            assert db.get(Image, current).is_active == (not allowed)
            if shared:
                assert db.get(Image, reference).is_active and path.is_file()


@pytest.mark.parametrize("legacy", ["player", "friend", "people", "people_list", "removed"])
@pytest.mark.parametrize("null_vision", [False, True])
async def test_cold_render_uses_the_same_legacy_cast_as_the_reader(slow_models, legacy, null_vision):
    from src.database.models import Game, GameState

    slow_models[1].set()
    name = "陆明" if legacy == "player" else "友人"
    with reader() as (game, user, auth):
        with SessionLocal.begin() as db:
            row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
            data = row.state_json.copy()
            if legacy in ("player", "friend"):
                db.get(Game, game).initial_state = {"player_name": data.pop("player_name")}
            else:
                people = [{"name": name, "role": "好友"}]
                data["characters"] = {}
                data["character_settings"] = {
                    "relationships": people if legacy == "people_list" else {"key_people": people}
                }
                if legacy == "removed":
                    data["collection_exclusions"] = {"characters": [name]}
            if null_vision:
                owner = db.get(Game, game)
                owner.initial_state = {**(owner.initial_state or {}), "life_vision": "勘探水道"}
                data["life_vision"] = None
            row.state_json = data
        session_store.remove(game, user)
        base = f"/api/collection/{game}"
        try:
            async with asgi(auth) as client:
                details = await client.get(base + "/details")
                assert details.status_code == 200
                if legacy != "removed":
                    assert name in details.text
                request = await client.post(
                    f"{base}/characters/{name}/generate-image", headers=headers()
                )
                if legacy == "removed":
                    assert request.status_code in (404, 409)
                    assert not slow_models[0].is_set()
                    return
                assert request.status_code == 202
                done = await result(client, base, request.json()["data"]["job_id"])
                assert done["status"] == "succeeded"
        finally:
            session = session_store.get(game, user)
            if session:
                session.game_loop.shutdown()
                session.game_loop.ai_generator.ai_client.client.close()


@pytest.mark.parametrize(
    "kind,name,change",
    [
        ("item", "木盒", "replace"),
        ("item", "木盒", "remove"),
        ("landmark", "古桥", "replace"),
        ("character", "友人", "replace"),
        ("character", "陆明", "actor"),
        ("landmark", "古桥", "era"),
        ("item", "木盒", "origin"),
        ("landmark", "古桥", "origin"),
        ("item", "木盒", "recreated"),
        ("item", "木盒", "live"),
        ("character", "友人", "live"),
        ("landmark", "古桥", "unrelated"),
    ],
)
async def test_only_matching_entry_is_published(slow_models, kind, name, change):
    started, release, expired = slow_models
    with reader() as (game, user, auth):
        base = f"/api/collection/{game}"
        path = f"{base}/{kind}s/{name}/generate-image"
        async with asgi(auth) as client:
            response = await client.post(path, headers=headers())
            assert response.status_code == 202
            key = response.json()["data"]["job_id"]
            try:
                assert await asyncio.to_thread(started.wait, 5)
                repeat = await client.post(path, headers=headers())
                assert repeat.json()["data"]["job_id"] == key
                saved = get_game_db()
                player = PlayerState.from_dict(saved.load_saved_game(game, user))
                if change in ("live", "recreated"):
                    player = session_store.get(game, user).game_loop.get_state()
                if change == "unrelated":
                    player.round_history.append({"event_description": "次日清晨。"})
                elif change == "recreated":
                    player.items[name] = player.items[name].copy()
                elif change == "origin":
                    # Same branch and era, but a newly confirmed story origin.
                    player.character_settings["story_origin"] = {"revision": 2}
                elif change == "era":
                    player.character_settings["story_origin"] = {"start_date": "0698-01-01"}
                elif change == "actor":
                    player.player_name = "新主角"
                elif change == "remove":
                    player.items.pop(name)
                else:
                    getattr(player, kind + "s")[name] = {"name": name, "description": "另一条目"}
                if change not in ("live", "recreated"):
                    assert saved.save_game_progress(game, player)
            finally:
                release.set()
                if change == "origin":
                    await asyncio.to_thread(wait_cancelled, key)
                    assert (await client.get(f"{base}/image-jobs/{key}")).status_code == 409
                else:
                    completed = await result(client, base, key)
                    expected = "succeeded" if change == "unrelated" else "cancelled"
                    assert completed["status"] == expected
            assert not expired.is_set()
            with SessionLocal() as db:
                assert db.query(Image).filter_by(game_id=game).count() == (
                    1 if change == "unrelated" else 0
                )


@pytest.mark.parametrize("replacement", ["另一条目", "木盒"])
async def test_retry_never_returns_a_reused_image_id(slow_models, replacement):
    slow_models[1].set()
    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        path = base + "/items/木盒/generate-image"
        request = headers()
        async with asgi(auth) as client:
            first = await client.post(path, headers=request)
            key = first.json()["data"]["job_id"]
            original = await result(client, base, key)
            assert original["status"] == "succeeded"
            assert (await client.delete(base + "/items/木盒")).status_code == 200
            assert (
                await client.post(base + "/items/create", json={"name": "木盒"})
            ).status_code == 200
            assert seed_image(game, "item", replacement) == original["image_id"]
            replay = await client.post(path, headers=request)
            assert replay.status_code == 202 and replay.json()["data"]["job_id"] == key
            expired = await result(client, base, key)
            assert expired["status"] == "cancelled" and expired["image_id"] is None


@pytest.mark.parametrize("slow_models", ["image-01", "MiniMax-H3-Image"], indirect=True)
@pytest.mark.parametrize("kind,name", [("item", "木盒"), ("character", "友人")])
async def test_redraw_leaves_the_only_connection_for_other_readers(slow_models, kind, name):
    started, release, expired = slow_models
    with reader() as (game, _, auth), reader() as (other, _, visitor):
        seed_image(game, kind, name)
        base = f"/api/collection/{game}"
        async with asgi(auth) as client:
            request = await client.post(
                f"{base}/{kind}s/{name}/regenerate-image",
                headers=headers(),
                json={"feedback": "浅青色"},
            )
            assert request.status_code == 202
            try:
                assert await asyncio.to_thread(started.wait, 5)
                detail = await client.get(f"/api/collection/{other}/details", headers=visitor)
                assert detail.status_code == 200 and not expired.is_set()
            finally:
                release.set()
                completed = await result(client, base, request.json()["data"]["job_id"])
            assert completed["status"] == "succeeded"


async def test_retirement_while_flushing_activation_cancels_the_result(slow_models):
    slow_models[1].set()
    paused, resume = Event(), Event()
    engine = SessionLocal.kw["bind"]

    def pause(conn, cursor, statement, params, context, many):
        if statement.startswith("UPDATE images SET is_active"):
            paused.set()
            assert resume.wait(5)

    with reader() as (game, user, auth):
        base = f"/api/collection/{game}"
        owner = session_store.get(game, user)
        async with asgi(auth) as client:
            event.listen(engine, "after_cursor_execute", pause)
            try:
                request = await client.post(base + "/items/木盒/generate-image", headers=headers())
                assert await asyncio.to_thread(paused.wait, 5)
                assert owner.commit_lock.acquire(blocking=False)
                owner.commit_lock.release()
                assert session_store.remove(game, user)
            finally:
                resume.set()
                try:
                    completed = await result(client, base, request.json()["data"]["job_id"])
                finally:
                    event.remove(engine, "after_cursor_execute", pause)
            assert completed["status"] == "cancelled"
            with SessionLocal() as db:
                assert db.query(Image).filter_by(game_id=game).count() == 0


async def test_existing_image_can_be_recovered_but_an_unverified_receipt_cannot(slow_models):
    started, release, _ = slow_models
    release.set()
    with reader() as (game, _, auth):
        original = seed_image(game, "item", "木盒")
        base = f"/api/collection/{game}"
        path = base + "/items/木盒/generate-image"
        request = headers()
        async with asgi(auth) as client:
            accepted = await client.post(path, headers=request)
            key = accepted.json()["data"]["job_id"]
            existing = await result(client, base, key)
            assert existing["status"] == "succeeded" and existing["image_id"] == original
            with SessionLocal.begin() as db:
                db.get(CollectionImageJob, key).result_fingerprint = None
            assert (await client.post(path, headers=request)).status_code == 202
            expired = await result(client, base, key)
            assert expired["status"] == "cancelled" and expired["image_id"] is None
            assert not started.is_set()


@pytest.mark.parametrize(
    "kind,name,redraw",
    [
        ("item", "木盒", False),
        ("landmark", "古桥", False),
        ("character", "友人", False),
        ("item", "木盒", True),
        ("character", "友人", True),
    ],
)
async def test_replaced_candidate_cannot_be_published_or_deleted(slow_models, kind, name, redraw):
    slow_models[1].set()
    engine = SessionLocal.kw["bind"]
    other = create_engine(engine.url, connect_args={"timeout": 1})
    with other.begin() as tx:
        assert tx.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"

    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        origin = seed_image(game, kind, name) if redraw else None
        op = "regenerate-image" if redraw else "generate-image"
        storage = ImageStorageService()
        path, backend = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "另一张图")
        candidate = replaced = None

        def swap(conn, cursor, statement, params, context, many):
            nonlocal candidate, replaced
            if statement.startswith("INSERT INTO images "):
                candidate = cursor.lastrowid
            # The first reload sees the just-committed candidate. A second
            # connection can replace it before the read cursor is consumed.
            if not candidate or replaced or "WHERE images.image_id = " not in statement:
                return
            with Session(other) as db, db.begin():
                old = db.get(Image, candidate)
                assert old is not None and not old.is_active
                replacement = Image(
                    game_id=game, entity_name=name, entity_key=old.entity_key,
                    image_type=old.image_type, prompt_text="另一张图", storage_path=path,
                    storage_type=backend, is_active=False,
                )
                db.delete(old)
                db.flush()
                db.add(replacement)
                db.flush()
                replaced = replacement.image_id

        event.listen(engine, "after_cursor_execute", swap)
        try:
            async with asgi(auth) as client:
                request = await client.post(
                    f"{base}/{kind}s/{name}/{op}", headers=headers(),
                    json={"feedback": "浅青色"} if redraw else None,
                )
                assert request.status_code == 202
                completed = await result(client, base, request.json()["data"]["job_id"])
        finally:
            event.remove(engine, "after_cursor_execute", swap)
            other.dispose()

        assert replaced and replaced == candidate
        assert completed["status"] == "cancelled" and completed["image_id"] is None
        with SessionLocal() as db:
            image = db.get(Image, replaced)
            assert image.storage_path == path and not image.is_active
            assert storage.get_full_path(path).exists()
            if origin:
                assert db.get(Image, origin).is_active
