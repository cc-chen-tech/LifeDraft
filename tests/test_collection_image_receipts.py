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
from src.services.image_service import shutdown_image_thread_pool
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
        busy = 0
        while True:
            response = await client.get(f"{base}/image-jobs/{job_id}")
            if response.status_code == 503:
                # As in the client, retry only the original receipt, never
                # the paid operation. Keep both the pool and total deadlines.
                assert response.json() == {"detail": {"code": "image_receipt_busy"}}
                assert response.headers["retry-after"] == "1"
                assert response.headers["cache-control"] == "no-store"
                busy += 1
                assert busy < 3
                await asyncio.sleep(1)
                continue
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


@pytest.mark.parametrize("wrong", ["same_name", "other_player", "unselected"])
@pytest.mark.parametrize("action", ["generate", "redraw", "explicit"])
async def test_render_and_read_use_the_same_role_and_active_portrait(slow_models, action, wrong):
    started, release, expired = slow_models
    with reader() as (game, _, auth):
        name = "友人" if wrong == "other_player" else "陆明"
        base = f"/api/collection/{game}"
        path = f"{base}/characters/{name}"
        original = seed_image(game, "character", name) if action != "generate" else None
        other = seed_image(game, "character", name)
        with SessionLocal.begin() as db:
            if original:
                row = db.get(Image, original)
                row.entity_key = None  # Legacy unkeyed image on this card.
                old_url = ImageStorageService().get_image_url(row.storage_path, row.storage_type)
            hidden = db.get(Image, other)
            if wrong != "same_name":
                hidden.entity_key = "player_main"
            if wrong == "unselected":
                hidden.metadata_json = {"batch_id": 87, "slot_index": 1}
            hidden.is_primary = wrong == "other_player"
            other_path = ImageStorageService().get_full_path(hidden.storage_path)
        async with asgi(auth) as client:
            async def visible():
                response = await client.get(base + "/details")
                assert response.status_code == 200
                return next(card["image_url"] for card in response.json()["characters"] if card["name"] == name)

            assert await visible() == (old_url if original else None)
            if original:
                options = {"image_id": original} if action == "explicit" else {}
                response = await client.post(
                    path + "/regenerate-image", headers=headers(), json={"feedback": "换成浅蓝衣衫", **options}
                )
            else:
                response = await client.post(path + "/generate-image", headers=headers())
            assert response.status_code == 202
            job_id = response.json()["data"]["job_id"]
            async with asyncio.timeout(5):
                # Poll while the provider is blocked, then let the worker finish
                # its writes before asking the one-connection pool for the result.
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    pending = await client.get(f"{base}/image-jobs/{job_id}")
                    assert pending.status_code == 200 and pending.json()["status"] == "running"
                    assert not expired.is_set()
                finally:
                    release.set()
                await asyncio.to_thread(shutdown_image_thread_pool, wait=True)
                receipt = await result(client, base, job_id)
            assert started.is_set()
            assert receipt["status"] == "succeeded" and receipt["image_id"] not in {original, other}
            with SessionLocal() as db:
                assert db.get(Image, other).is_active
                assert os.path.isfile(other_path)
                old = db.get(Image, original) if original else None
                assert old is None or not old.is_active
                new = db.get(Image, receipt["image_id"])
                url = ImageStorageService().get_image_url(new.storage_path, new.storage_type)
            assert await visible() == url
            with SessionLocal.begin() as db:
                db.get(Image, receipt["image_id"]).entity_key = (
                    "player_main" if name == "友人" else "npc_陆明"
                )
            assert (await result(client, base, job_id))["status"] == "cancelled"


@pytest.mark.parametrize("kind,name", [
    ("character", "友人"), ("item", "木盒"), ("landmark", "古桥"),
])
@pytest.mark.parametrize("raw", ["{", '{"slot_index":[3]}'])
async def test_unreadable_card_cannot_acknowledge_a_render_or_start_a_paid_retry(slow_models, kind, name, raw):
    started, release, _ = slow_models
    release.set()
    with reader() as (game, _, auth):
        image_id = seed_image(game, kind, name)
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql("UPDATE images SET metadata_json=? WHERE image_id=?", (raw, image_id))
        async with asgi(auth) as client:
            response = await client.post(
                f"/api/collection/{game}/{kind}s/{name}/generate-image", headers=headers()
            )
            assert response.status_code == 409
            assert not started.is_set()


@pytest.mark.parametrize("source", ["regular", "missing_batch_metadata", "corrupt", "corrupt_with_older"])
async def test_slot_membership_and_legacy_art_are_not_interchangeable(slow_models, source):
    from src.database.models import (
        PortraitCandidateBatch, PortraitCandidateSlot, PortraitImageGenerationJob,
    )

    started, release, _ = slow_models
    release.set()
    with reader() as (game, user, auth):
        base = f"/api/collection/{game}"
        older = seed_image(game, "character", "陆明") if source == "corrupt_with_older" else None
        candidate = seed_image(game, "character", "陆明")
        with SessionLocal.begin() as db:
            if older:
                db.get(Image, older).entity_key = None
            row = db.get(Image, candidate)
            row.entity_key = "player_main"
            row.is_primary = False
            db.flush()
            if source == "missing_batch_metadata":
                job = PortraitImageGenerationJob(
                    game_id=game, user_id=user, request_json={"operation": "candidate_batch"},
                    status="succeeded",
                )
                db.add(job)
                db.flush()
                batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="fresh")
                db.add(batch)
                db.flush()
                db.add(PortraitCandidateSlot(
                    batch_id=batch.batch_id, slot_index=1, image_id=candidate, status="ready",
                ))
            if source.startswith("corrupt"):
                db.connection().exec_driver_sql(
                    "UPDATE images SET metadata_json=? WHERE image_id=?", ("{", candidate)
                )
        async with asgi(auth) as client:
            page = await client.get(base + "/details")
            assert page.status_code == 200
            player = next(card for card in page.json()["characters"] if card["name"] == "陆明")
            assert bool(player["image_url"]) == (source in ("regular", "corrupt_with_older"))
            response = await client.post(base + "/characters/陆明/generate-image", headers=headers())
            if source == "corrupt":
                if response.status_code == 202:
                    await result(client, base, response.json()["data"]["job_id"])
                assert response.status_code == 409 and not started.is_set()
                return
            assert response.status_code == 202
            receipt = await result(client, base, response.json()["data"]["job_id"])
            assert receipt["status"] == "succeeded"
            if source == "missing_batch_metadata":
                assert started.is_set() and receipt["image_id"] != candidate
            else:
                assert not started.is_set() and receipt["image_id"] == (older or candidate)


async def test_a_previous_selection_stops_being_a_current_receipt_even_if_it_remains_active(slow_models):
    from src.database.models import PortraitSelection

    started, _, _ = slow_models
    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        first, second = (seed_image(game, "character", "陆明") for _ in range(2))
        with SessionLocal.begin() as db:
            for image_id in (first, second):
                db.get(Image, image_id).entity_key = "player_main"
            db.add(PortraitSelection(game_id=game, image_id=first, is_user_selected=True))
        async with asgi(auth) as client:
            response = await client.post(base + "/characters/陆明/generate-image", headers=headers())
            assert response.status_code == 202
            job_id = response.json()["data"]["job_id"]
            assert (await result(client, base, job_id))["image_id"] == first
            with SessionLocal.begin() as db:
                db.get(PortraitSelection, game).image_id = second
            assert (await result(client, base, job_id))["status"] == "cancelled"
            assert not started.is_set()


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize("kind,name", [("character", "陆明"), ("character", "友人"), ("item", "木盒")])
async def test_clock_rollback_cannot_publish_an_invisible_redraw(slow_models, kind, name, sync):
    from datetime import datetime, timedelta

    started, release, _ = slow_models
    release.set()
    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        images = [seed_image(game, kind, name) for _ in range(2)]
        files = {}
        storage = ImageStorageService()
        with SessionLocal.begin() as db:
            for hours, image_id in zip((3, 2), images):
                image = db.get(Image, image_id)
                if name == "陆明":
                    image.entity_key = "player_main"
                image.created_at = datetime.utcnow() + timedelta(hours=hours)
                path = storage.get_full_path(image.storage_path)
                files[path] = path.read_bytes()
            first = db.get(Image, images[0])
            expected = storage.get_image_url(first.storage_path, first.storage_type)
        async with asgi(auth) as client:
            async def visible():
                page = await client.get(base + "/details")
                assert page.status_code == 200
                return next(c["image_url"] for c in page.json()[kind + "s"] if c["name"] == name)

            assert await visible() == expected
            options = headers()
            if sync:
                options.pop("Prefer")
            response = await client.post(
                f"{base}/{kind}s/{name}/regenerate-image", headers=options, json={"feedback": "换成蓝色"}
            )
            assert response.status_code == (409 if sync else 202)
            job_id = options["X-Operation-ID"]
            receipt = await result(client, base, job_id)
            assert started.is_set() and receipt["status"] == "cancelled" and not receipt["image_id"]
            with SessionLocal() as db:
                job = db.get(CollectionImageJob, job_id)
                assert job.status == "cancelled" and job.image_id is None and job.active_key is None
                rows = db.query(Image).filter_by(game_id=game).all()
                assert {row.image_id for row in rows} == set(images) and all(row.is_active for row in rows)
            assert await visible() == expected
            assert all(path.read_bytes() == data for path, data in files.items())


@pytest.mark.parametrize("cold", [False, True])
async def test_busy_receipt_is_retryable_without_replaying_the_paid_request(slow_models, request, cold):
    slow_models[1].set()
    with reader() as (game, user, auth):
        base = f"/api/collection/{game}"
        original = seed_image(game, "item", "木盒")
        async with asgi(auth) as client:
            response = await client.post(
                base + "/items/木盒/regenerate-image", headers=headers(), json={"feedback": "蓝色"}
            )
            assert response.status_code == 202
            key = response.json()["data"]["job_id"]
            async with asyncio.timeout(5):
                await asyncio.to_thread(shutdown_image_thread_pool, wait=True)
                if cold:
                    assert session_store.remove(game, user)
                # Keep the only connection checked out through the first read.
                with SessionLocal.kw["bind"].connect():
                    busy = await client.get(f"{base}/image-jobs/{key}")
                assert busy.status_code == 503
                assert busy.headers["retry-after"] == "1"
                assert busy.headers["cache-control"] == "no-store"
                assert busy.json() == {"detail": {"code": "image_receipt_busy"}}
                final = await result(client, base, key)
            assert final["status"] == "succeeded" and final["image_id"] != original
            assert len(request.node.stash[_IMAGE_REQUESTS]["matches"]) == 1
            with SessionLocal() as db:
                assert db.query(CollectionImageJob).filter_by(game_id=game).one().job_id == key


async def test_item_with_a_stray_portrait_key_cannot_outrank_the_latest_item(slow_models):
    slow_models[1].set()
    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        older, current = (seed_image(game, "item", "木盒") for _ in range(2))
        with SessionLocal.begin() as db:
            stale = db.get(Image, older)
            stale.entity_key, stale.is_primary = "player_main", True
            item = db.get(Image, current)
            url = ImageStorageService().get_image_url(item.storage_path, item.storage_type)
        async with asgi(auth) as client:
            page = await client.get(base + "/details")
            assert page.json()["items"][0]["image_url"] == url
            response = await client.post(
                base + "/items/木盒/regenerate-image", headers=headers(), json={"feedback": "换成蓝色"}
            )
            assert response.status_code == 202
            assert (await result(client, base, response.json()["data"]["job_id"]))["status"] == "succeeded"
            with SessionLocal() as db:
                assert db.get(Image, older).is_active and not db.get(Image, current).is_active


@pytest.mark.parametrize("kind,name,conflicting", [
    ("character", "陆明", False), ("item", "木盒", True), ("item", "木盒", False),
])
async def test_redraw_only_rebinds_the_same_games_portrait_slots(slow_models, kind, name, conflicting):
    from src.database.models import (
        Game, PortraitCandidateBatch, PortraitCandidateSlot, PortraitImageGenerationJob, PortraitSelection,
    )

    slow_models[1].set()
    with reader() as (game, user, auth), reader() as (other, stranger, _):
        base = f"/api/collection/{game}"
        current = seed_image(game, kind, name)
        batches = []
        with SessionLocal.begin() as db:
            if kind == "character" or conflicting:
                db.get(Image, current).entity_key = "player_main"
                db.add(PortraitSelection(game_id=game, image_id=current, is_user_selected=True))
            sibling = Game(user_id=user, initial_state={})
            db.add(sibling)
            db.flush()
            for game_id, owner in (
                (game, user), (sibling.game_id, user), (other, stranger), (game, stranger)
            ):
                if kind == "item" and not conflicting and game_id == game:
                    continue  # Only unrelated saves reference this ordinary object.
                job = PortraitImageGenerationJob(
                    game_id=game_id, user_id=owner, request_json={"operation": "candidate_batch"},
                    status="succeeded",
                )
                db.add(job)
                db.flush()
                batch = PortraitCandidateBatch(game_id=game_id, user_id=owner, job_id=job.job_id, mode="fresh")
                db.add(batch)
                db.flush()
                batches.append(batch.batch_id)
                db.add(PortraitCandidateSlot(
                    batch_id=batch.batch_id, slot_index=1, image_id=current, status="ready",
                ))
        async with asgi(auth) as client:
            response = await client.post(
                f"{base}/{kind}s/{name}/regenerate-image", headers=headers(), json={"feedback": "换成蓝色"}
            )
            if conflicting:
                # A selected portrait and a prop cannot share the same source.
                assert response.status_code == 409
                assert not slow_models[0].is_set()
                with SessionLocal() as db:
                    assert db.get(Image, current).is_active
                    assert db.get(PortraitSelection, game).image_id == current
                    assert [db.get(PortraitCandidateSlot, (b, 1)).image_id for b in batches] == [current] * 4
                return
            assert response.status_code == 202
            receipt = await result(client, base, response.json()["data"]["job_id"])
            assert receipt["status"] == "succeeded" and receipt["image_id"] != current
        expected = receipt["image_id"] if kind == "character" else current
        with SessionLocal() as db:
            bound = [db.get(PortraitCandidateSlot, (batch_id, 1)).image_id for batch_id in batches]
            if kind == "character":
                assert bound == [expected, current, current, current]
                assert db.get(PortraitSelection, game).image_id == expected
            else:
                assert bound == [current, current]
                assert db.get(PortraitSelection, game) is None


@pytest.mark.parametrize("kind,name", [("character", "陆明"), ("character", "友人"), ("item", "木盒")])
@pytest.mark.parametrize("change", ["selection", "same_id", "current", "legacy"])
async def test_redraw_is_bound_to_the_version_on_the_visible_card(slow_models, kind, name, change):
    from src.services.image.ownership import StoredImage

    started, release, _ = slow_models
    release.set()
    with reader() as (game, _, auth):
        base = f"/api/collection/{game}"
        target = f"{base}/{kind}s/{name}/regenerate-image"
        first = seed_image(game, kind, name)
        player = name == "陆明"
        with SessionLocal.begin() as db:
            image = db.get(Image, first)
            if player:
                image.entity_key = "player_main"
                image.is_primary = True
            fingerprint = StoredImage.capture(image).fingerprint()

        async with asgi(auth) as client:
            async def visible():
                page = await client.get(base + "/details")
                assert page.status_code == 200
                return next(row for row in page.json()[kind + "s"] if row["name"] == name)

            original = await visible()
            assert original["image_url"]
            if change == "selection":
                second = seed_image(game, kind, name)
                if player:
                    with SessionLocal.begin() as db:
                        db.get(Image, second).entity_key = "player_main"
                    selected = await client.put(
                        "/api/images/character/selection", json={"game_id": game, "image_id": second}
                    )
                    assert selected.status_code == 200
            elif change == "same_id":
                with SessionLocal.begin() as db:
                    db.get(Image, first).version += 1

            payload = {"feedback": "换成蓝色"}
            if change != "legacy":
                payload["image_fingerprint"] = fingerprint
            result_before = await visible()
            response = await client.post(target, json=payload, headers=headers())
            receipt = None
            if response.status_code == 202:
                receipt = await result(client, base, response.json()["data"]["job_id"])
            if change in ("selection", "same_id"):
                assert response.status_code == 409
                assert not started.is_set()
                assert await visible() == result_before
                with SessionLocal() as db:
                    assert db.query(CollectionImageJob).filter_by(game_id=game).count() == 0
                    assert db.get(Image, first).is_active
                    if change == "selection":
                        assert db.get(Image, second).is_active
                assert result_before["image_fingerprint"] != fingerprint
            else:
                assert response.status_code == 202 and receipt is not None
                assert started.is_set() and receipt["status"] == "succeeded"
                assert (await visible())["image_fingerprint"] == receipt["image_fingerprint"] != fingerprint
            assert original["image_fingerprint"] == fingerprint


@pytest.mark.parametrize("kind,name", [("item", "木盒"), ("character", "友人")])
async def test_redraw_replay_keeps_the_original_version_and_receipt(slow_models, kind, name):
    started, release, expired = slow_models
    with reader() as (game, _, auth):
        seed_image(game, kind, name)
        base = f"/api/collection/{game}"
        target = f"{base}/{kind}s/{name}/regenerate-image"
        original = headers()
        async with asgi(auth) as client:
            cards = (await client.get(base + "/details")).json()[kind + "s"]
            card = next(row for row in cards if row["name"] == name)
            payload = {"feedback": "青色", "image_fingerprint": card["image_fingerprint"]}
            initial = await client.post(target, headers=original, json=payload)
            assert initial.status_code == 202
            job_id = initial.json()["data"]["job_id"]
            try:
                assert await asyncio.to_thread(started.wait, 5)
                joined = await client.post(target, headers=headers(), json=payload)
                assert joined.status_code == 202 and joined.json()["data"]["job_id"] == job_id
                stale = {**payload, "image_fingerprint": "0" * 64}
                assert (await client.post(target, headers=headers(), json=stale)).status_code == 409
            finally:
                release.set()
                receipt = await result(client, base, job_id)
            assert not expired.is_set() and receipt["status"] == "succeeded"
            replay = await client.post(target, headers=original, json=payload)
            assert replay.status_code == 202 and replay.json()["data"]["job_id"] == job_id
            changed = {**payload, "image_fingerprint": receipt["image_fingerprint"]}
            assert (await client.post(target, headers=original, json=changed)).status_code == 409
            assert (await client.post(target, json=payload)).status_code == 409
            with SessionLocal() as db:
                assert db.query(CollectionImageJob).filter_by(game_id=game).count() == 1


@pytest.mark.parametrize("kind,name", [("character", "友人"), ("item", "木盒"), ("location", "古桥")])
@pytest.mark.parametrize("evidence", ["plain", "selection", "batch", "ready"])
async def test_a_portrait_never_becomes_a_named_card_by_changing_its_type(
    slow_models, kind, name, evidence,
):
    from src.database.collection_snapshot import read_collection_images
    from src.database.models import GameState, PortraitSelection
    from src.services.image.collection_keys import visible_card_images
    from tests.test_portrait_rewind_branch import completed_batch

    slow_models[1].set()
    with reader() as (game, user, _):
        if evidence == "ready":
            _, _, current = completed_batch(ImageStorageService().local_path, user, game)
        else:
            current = seed_image(game, kind, name)
        with SessionLocal.begin() as db:
            row = db.get(Image, current)
            row.entity_name, row.image_type = name, kind
            prefix = {"character": "npc", "location": "landmark", "item": "item"}[kind]
            row.entity_key = f"{prefix}_{name}"
            row.metadata_json = {"batch_id": 1} if evidence == "batch" else None
            if evidence == "ready":
                db.delete(db.get(PortraitSelection, game))
            elif evidence == "selection":
                db.add(PortraitSelection(game_id=game, image_id=current, is_user_selected=True))
        state = session_store.get(game, user).game_loop.get_state()
        point = get_game_db().create_save_point(game, user, state)
        assert point
        expected = [current] if evidence == "plain" else []
        with SessionLocal() as db:
            cards = visible_card_images(db, game, player_name="陆明")
            assert [image.image_id for _, _, image in cards] == expected
            refs = read_collection_images(db.get(GameState, point).collection_images)
            assert [ref.image_id for ref in refs or ()] == expected
            assert db.get(Image, current).is_active


@pytest.mark.parametrize("key", ["location_古桥", "location_1", None])
async def test_replacing_invalid_portrait_evidence_cannot_release_the_same_image_as_gallery_art(
    slow_models, key,
):
    from src.database.models import PortraitSelection
    from tests.test_collection_snapshot_restore import confirm

    slow_models[1].set()
    with reader() as (game, user, _):
        first = seed_image(game, "location", "古桥")
        other = seed_image(game, "location", "古桥")
        with SessionLocal.begin() as db:
            db.get(Image, first).entity_key = key
            db.get(Image, other).entity_key = key
            db.add(PortraitSelection(game_id=game, image_id=first, is_user_selected=True))
        state = session_store.get(game, user).game_loop.get_state()
        point = get_game_db().create_save_point(game, user, state)
        assert point
        assert confirm(game, user, point).save_branch
        with SessionLocal() as db:
            assert db.get(PortraitSelection, game) is None
            assert not db.get(Image, first).is_active
            assert db.get(Image, other).is_active
