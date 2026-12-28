"""File SQLite and loopback HTTP contracts for late portrait work."""

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event

from config.settings import settings
from src.ai.image_client import ImageClient
from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES
from src.database.game_repository import GameRepository
from src.database.models import (
    Base, Game, Image, PortraitImageGenerationJob, SessionLocal, User,
)
from src.services.image_service import ImageService, ImageServiceError
from src.services.image_storage import ImageStorageService
from src.services.portrait_image_jobs import PortraitImageJobService, run_portrait_image_job

pytestmark = [pytest.mark.integration]


@pytest.fixture
def portraits(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'portraits.sqlite'}")
    Base.metadata.create_all(engine)
    storage = ImageStorageService(storage_type="local", local_path=tmp_path / "media")
    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_payload(self, content_type, body):
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.send_payload("image/png", _LOCAL_E2E_IMAGE_BYTES)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/chat/completions"):
                payload = {
                    "id": "local", "object": "chat.completion", "model": "local", "created": 1,
                    "choices": [{
                        "index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"hair":"short"}'},
                    }],
                }
            else:
                payload = {"data": [{"url": url + "/asset.png"}]}
            self.send_payload("application/json", json.dumps(payload).encode())

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        old_bind = SessionLocal.kw["bind"]
        session = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        old_key, old_url = settings.SCENE_ANALYZER_API_KEY, settings.SCENE_ANALYZER_BASE_URL
        previous = os.environ.pop("MINIMAX_E2E_LOCAL_IMAGE", None)
        settings.SCENE_ANALYZER_API_KEY, settings.SCENE_ANALYZER_BASE_URL = "loopback", url
        SessionLocal.configure(bind=engine)
        session.start()
        try:
            def service(db):
                return ImageService(db, ImageClient(api_key="loopback", base_url=url), storage)

            with SessionLocal.begin() as db:
                db.add_all(
                    User(user_id=i, private_id=uuid4().hex, public_id=f"test{i}") for i in (1, 2)
                )
            games = GameRepository()
            old = games.create_game(user_id=1, initial_state=_origin(1))
            sibling = games.create_game(user_id=2)
            yield engine, storage, requests, old, sibling, service
        finally:
            server.shutdown()
            session.join(2)
            SessionLocal.configure(bind=old_bind)
            settings.SCENE_ANALYZER_API_KEY, settings.SCENE_ANALYZER_BASE_URL = old_key, old_url
            if previous is not None:
                os.environ["MINIMAX_E2E_LOCAL_IMAGE"] = previous
            engine.dispose()


def _origin(revision):
    return {"character_settings": {"story_origin": {"revision": revision}}}


def _portrait(storage, game_id, *, location=None):
    if location is None:
        location, _ = storage.save_image(
            _LOCAL_E2E_IMAGE_BYTES, game_id, "character", "other"
        )
    with SessionLocal.begin() as db:
        image = Image(
            game_id=game_id, image_type="character", entity_key="player_main",
            entity_name="Other", prompt_text="other", storage_path=location, is_active=True,
        )
        db.add(image)
        db.flush()
        return image.image_id, location


def _enqueue(game_id, source=None):
    request = {
        "game_id": game_id, "entity_name": "Traveler", "description": "Ordinary traveler",
    }
    if source is not None:
        request.update(operation="regenerate_fresh", source_image_id=source, use_deepseek_prompt=False)
    with SessionLocal() as db:
        job, reused = PortraitImageJobService(db).enqueue(1, request)
        assert not reused
        return job.job_id


@pytest.mark.parametrize("operation", ["generate", "regenerate", "regenerate_fresh"])
@pytest.mark.parametrize("change", [None, "new_owner", "new_origin"])
def test_legacy_save_preserves_authenticated_portrait_jobs_until_superseded(
    portraits, operation, change
):
    from src.api.routers.images import verify_game_ownership, verify_image_ownership

    _, storage, requests, game, _, service = portraits
    with SessionLocal.begin() as db:
        db.get(Game, game).user_id = None
    source = None if operation == "generate" else _portrait(storage, game)[0]
    with SessionLocal() as db:
        assert verify_game_ownership(db, game, 1).user_id is None
        request = {"game_id": game, "entity_name": "Traveler", "description": "At the gate"}
        if source is not None:
            assert verify_image_ownership(db, source, 1).game_id == game
            request.update(operation=operation, source_image_id=source, use_deepseek_prompt=False)
        queued, reused = PortraitImageJobService(db).enqueue(1, request)
        assert not reused and queued.status == "queued"
        job_id = queued.job_id

    with SessionLocal.begin() as db:
        if change == "new_owner":
            db.get(Game, game).user_id = 2
        elif change == "new_origin":
            db.get(Game, game).initial_state = _origin(2)
    run_portrait_image_job(job_id, image_service_factory=service)
    with SessionLocal() as db:
        job = db.get(PortraitImageGenerationJob, job_id)
        if change:
            assert not requests and job.status == "failed"
            assert job.error_code == "story_origin_superseded" and job.image_id is None
            if source is not None:
                assert db.get(Image, source).is_active
            return
        assert job.status == "succeeded" and job.user_id == 1 and job.image_id != source
        assert requests.count(("/v1/images/edits" if operation == "regenerate" else "/v1/images/generations")) == 1
        saved = db.get(Image, job.image_id)
        assert saved.game_id == game and saved.is_active
        assert storage.get_full_path(saved.storage_path).is_file()
        if source is not None:
            assert not db.get(Image, source).is_active


def test_worker_persists_image_result_with_an_independent_session(portraits):
    _, storage, requests, game, _, service = portraits
    job_id = _enqueue(game)
    run_portrait_image_job(job_id, image_service_factory=service)
    assert requests == ["/v1/chat/completions", "/v1/images/generations", "/v1/asset.png"]
    with SessionLocal() as db:
        job = db.get(PortraitImageGenerationJob, job_id)
        assert job.status == "succeeded" and job.attempt_count == 1 and job.error_code is None
        saved = db.get(Image, job.image_id)
        assert saved.game_id == game and saved.is_active
        assert storage.get_full_path(saved.storage_path).is_file()


@pytest.mark.parametrize("replacement", ["other-game", "same-game", "after-insert", "edited"])
def test_late_callback_cannot_publish_or_remove_a_reused_image_id(portraits, replacement):
    engine, storage, requests, game, sibling, service = portraits
    source = _portrait(storage, game)[0] if replacement == "edited" else None
    job_id = _enqueue(game, source)
    swapped = {}

    def replace():
        if swapped or "/v1/images/generations" not in requests:
            return
        with SessionLocal() as db:
            generated = db.query(Image).order_by(Image.image_id.desc()).first()
            swapped["generated_id"] = generated.image_id
        destination = game
        if replacement == "other-game":
            games = GameRepository()
            assert games.delete_saved_game(game, 1)
            destination = games.create_game(user_id=2)
            assert destination not in (game, sibling)
        else:
            with SessionLocal.begin() as db:
                db.delete(db.get(Image, swapped["generated_id"]))
                if replacement == "edited":
                    db.get(Game, game).initial_state = _origin(2)
        new_id, path = _portrait(storage, destination)
        swapped.update(new_id=new_id, game=destination, path=path)

    def before_lock(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE games SET game_id=games.game_id"):
            replace()

    def after_save(_session):
        replace()

    if replacement == "after-insert":
        event.listen(SessionLocal, "after_commit", after_save)
    else:
        event.listen(engine, "before_cursor_execute", before_lock)
    try:
        run_portrait_image_job(job_id, image_service_factory=service)
    finally:
        if replacement == "after-insert":
            event.remove(SessionLocal, "after_commit", after_save)
        else:
            event.remove(engine, "before_cursor_execute", before_lock)

    assert swapped["new_id"] == swapped["generated_id"]
    with SessionLocal() as db:
        current = db.get(Image, swapped["new_id"])
        assert current.game_id == swapped["game"] and current.storage_path == swapped["path"]
        assert current.is_active
        assert storage.get_full_path(swapped["path"]).is_file()
        job = db.get(PortraitImageGenerationJob, job_id)
        assert job.status == "failed" and job.image_id is None


@pytest.mark.parametrize("replacement", ["same-game", "other-game", "legacy"])
def test_queued_redraw_cannot_use_a_replaced_source(portraits, replacement):
    _, storage, requests, game, sibling, service = portraits
    source, _ = _portrait(storage, game)
    job_id = _enqueue(game, source)
    with SessionLocal.begin() as db:
        if replacement == "legacy":
            job = db.get(PortraitImageGenerationJob, job_id)
            request = dict(job.request_json)
            request.pop("source_fingerprint", None)
            job.request_json = request
        db.delete(db.get(Image, source))
    new_id, path = _portrait(storage, sibling if replacement == "other-game" else game)
    assert new_id == source
    run_portrait_image_job(job_id, image_service_factory=service)
    assert requests == []
    with SessionLocal() as db:
        assert db.get(PortraitImageGenerationJob, job_id).status == "failed"
        assert db.query(Image).one().is_active
        assert storage.get_full_path(path).is_file()


def test_cleanup_keeps_the_same_file_referenced_by_another_game(portraits):
    _, storage, _, game, sibling, service = portraits
    image_id, path = _portrait(storage, game)
    _portrait(storage, sibling, location=path)
    with SessionLocal() as db:
        old = db.get(Image, image_id)
        old.is_active = False
        db.commit()
        service(db).delete_image_files([old])
    assert storage.get_full_path(path).is_file()


def test_job_commit_failure_is_reported_as_persistence(portraits, caplog):
    from config.logging_config import JsonLogFormatter

    caplog.set_level(logging.INFO)
    engine, _, requests, game, _, service = portraits
    job_id = _enqueue(game)
    with engine.begin() as db:
        db.exec_driver_sql(
            "CREATE TRIGGER reject_success BEFORE UPDATE ON portrait_image_generation_jobs "
            "WHEN NEW.status = 'succeeded' "
            "BEGIN SELECT RAISE(ABORT, 'private story sk-private-test-secret'); END"
        )
    run_portrait_image_job(job_id, image_service_factory=service)
    assert "/v1/images/generations" in requests
    records = [json.loads(JsonLogFormatter().format(record)) for record in caplog.records]
    assert "private story" not in json.dumps(records)
    assert "sk-private-test-secret" not in json.dumps(records)
    [terminal] = [entry for entry in records if entry.get("event") == "portrait_job_finished"]
    assert terminal["phase"] == "persistence" and terminal["outcome"] == "failed"
    with SessionLocal() as db:
        assert not db.query(Image).one().is_active
        assert db.get(PortraitImageGenerationJob, job_id).status == "failed"


def test_duplicate_delivery_cannot_publish_or_charge_a_second_attempt(portraits):
    _, _, requests, game, _, service = portraits
    job_id = _enqueue(game)
    redelivered = False

    def deliver_again(_session):
        nonlocal redelivered
        if not redelivered:
            redelivered = True
            run_portrait_image_job(job_id, image_service_factory=service)

    event.listen(SessionLocal, "after_commit", deliver_again)
    try:
        run_portrait_image_job(job_id, image_service_factory=service)
    finally:
        event.remove(SessionLocal, "after_commit", deliver_again)
    assert redelivered
    assert requests.count("/v1/images/generations") == 1
    with SessionLocal() as db:
        job = db.get(PortraitImageGenerationJob, job_id)
        assert job.status == "succeeded" and job.attempt_count == 1
        assert db.query(Image).one().is_active


@pytest.mark.parametrize("queued", [False, True])
def test_redraw_cannot_retire_a_source_replaced_during_generation(portraits, queued):
    _, storage, requests, game, _, service = portraits
    source, old_path = _portrait(storage, game)
    new_path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, "character", "replacement")
    job_id = _enqueue(game, source) if queued else None
    swapped = False

    def swap_source(_session):
        nonlocal swapped
        if swapped or "/v1/images/generations" not in requests:
            return
        swapped = True
        with SessionLocal.begin() as db:
            db.get(Image, source).storage_path = new_path

    event.listen(SessionLocal, "after_commit", swap_source)
    try:
        if queued:
            run_portrait_image_job(job_id, image_service_factory=service)
        else:
            with SessionLocal() as db, pytest.raises(ImageServiceError):
                service(db).regenerate_fresh_image(source, use_deepseek_prompt=False)
    finally:
        event.remove(SessionLocal, "after_commit", swap_source)
    assert swapped and new_path != old_path
    with SessionLocal() as db:
        [live] = db.query(Image).filter_by(is_active=True).all()
        assert live.image_id == source and live.storage_path == new_path
        assert storage.get_full_path(new_path).is_file()
        if queued:
            assert db.get(PortraitImageGenerationJob, job_id).status == "failed"


def test_late_failure_cannot_clear_a_newer_successful_attempt(portraits):
    engine, storage, requests, game, _, service = portraits
    job_id = _enqueue(game)
    finished = []

    @event.listens_for(engine, "before_cursor_execute")
    def finish_new_attempt(conn, cursor, statement, parameters, context, executemany):
        if (finished or not statement.startswith("UPDATE games SET game_id=games.game_id")
                or "/v1/images/generations" not in requests):
            return
        live, _ = _portrait(storage, game)
        finished.append(live)
        with SessionLocal.begin() as db:
            job = db.get(PortraitImageGenerationJob, job_id)
            job.attempt_count += 1
            job.status, job.image_id = "succeeded", live
            db.connection().exec_driver_sql(
                "CREATE TRIGGER reject_late_lock BEFORE UPDATE OF game_id ON games "
                "BEGIN SELECT RAISE(ABORT, 'old worker stopped'); END"
            )

    run_portrait_image_job(job_id, image_service_factory=service)
    with SessionLocal() as db:
        job = db.get(PortraitImageGenerationJob, job_id)
        assert [job.image_id] == finished
        assert job.status == "succeeded" and job.error_code is None
        assert db.get(Image, job.image_id).is_active


@pytest.mark.parametrize("queued", [False, True])
def test_redraw_keeps_the_other_games_portrait_and_publishes_only_its_own(portraits, queued):
    _, storage, requests, game, sibling, service = portraits
    source, path = _portrait(storage, game)
    other, other_path = _portrait(storage, sibling)
    if queued:
        job_id = _enqueue(game, source)
        run_portrait_image_job(job_id, image_service_factory=service)
        with SessionLocal() as db:
            job = db.get(PortraitImageGenerationJob, job_id)
            assert job.status == "succeeded"
            image_id = job.image_id
    else:
        with SessionLocal() as db:
            [created] = service(db).regenerate_fresh_image(source, use_deepseek_prompt=False)
            image_id = created.image_id
    with SessionLocal() as db:
        assert db.get(Image, other).is_active and storage.get_full_path(other_path).is_file()
        assert not db.get(Image, source).is_active and not storage.get_full_path(path).exists()
        live = db.query(Image).filter_by(game_id=game, is_active=True).one()
        assert live.image_id == image_id and storage.get_full_path(live.storage_path).is_file()
    assert requests.count("/v1/images/generations") == 1


@pytest.fixture
def write_image(portraits, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from config.settings import Settings
    from src.api.deps import create_token
    from src.api.routers.images import router

    _, storage, _, _, _, _ = portraits
    app = FastAPI()
    app.include_router(router, prefix="/images")
    secret = os.environ.get("JWT_SECRET")
    os.environ["JWT_SECRET"] = uuid4().hex
    key, url = Settings.IMAGE_API_KEY, Settings.IMAGE_API_BASE_URL
    Settings.IMAGE_API_KEY, Settings.IMAGE_API_BASE_URL = "loopback", settings.SCENE_ANALYZER_BASE_URL
    # ImageStorageService reads the instance. A prior test can leave instance
    # defaults masking class attributes and silently drop the edit reference.
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", storage.local_path)
    try:
        with TestClient(app) as client:
            def submit(operation, image_id, actor=1):
                headers = {"Cookie": f"auth_token={create_token(actor)}"} if actor else {}
                if operation == "read":
                    return client.get(f"/images/{image_id}", headers=headers)
                if operation == "delete":
                    return client.delete(f"/images/{image_id}", headers=headers)
                return client.post(f"/images/{operation}", json={"image_id": image_id}, headers=headers)

            yield submit
    finally:
        Settings.IMAGE_API_KEY, Settings.IMAGE_API_BASE_URL = key, url
        if secret is None:
            os.environ.pop("JWT_SECRET", None)
        else:
            os.environ["JWT_SECRET"] = secret


@pytest.mark.parametrize("operation", ["delete", "regenerate", "regenerate-fresh"])
def test_only_owner_can_write_a_portrait(portraits, write_image, operation):
    _, storage, requests, game, _, _ = portraits
    image_id, path = _portrait(storage, game)
    assert write_image(operation, image_id, actor=None).status_code == 401
    assert write_image(operation, image_id, actor=2).status_code == 404
    assert write_image(operation, image_id + 1).status_code == 404
    with SessionLocal() as db:
        assert db.get(Image, image_id).is_active
        last_save = db.get(Game, game).updated_at
    assert not requests
    response = write_image(operation, image_id)
    assert response.status_code == 200
    with SessionLocal() as db:
        assert not db.get(Image, image_id).is_active
        assert db.get(Game, game).updated_at == last_save
        if operation == "delete":
            assert response.json()["success"] and storage.get_full_path(path).is_file()
            assert not requests
        else:
            [created] = response.json()["images"]
            assert db.get(Image, created["image_id"]).is_active
            assert created["game_id"] == game and created["image_id"] != image_id
            assert requests.count(("/v1/images/edits" if operation == "regenerate" else "/v1/images/generations")) == 1
            assert requests.count("/v1/chat/completions") == (2 if operation == "regenerate-fresh" else 1)


@pytest.mark.parametrize("operation", [
    "delete", "regenerate", "regenerate-fresh",
    "character/regenerate-async", "character/regenerate-fresh-async",
])
@pytest.mark.parametrize("same_game", [True, False])
def test_write_stays_bound_to_the_checked_image(portraits, write_image, operation, same_game):
    engine, storage, requests, game, sibling, _ = portraits
    image_id, _ = _portrait(storage, game)
    target = game if same_game else sibling
    new_path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, target, "character", "replacement")
    queued = operation.endswith("-async")
    if queued:
        # Do not let a regression schedule background work past the end of the test.
        with engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TRIGGER reject_stale_job BEFORE INSERT ON portrait_image_generation_jobs "
                "BEGIN SELECT RAISE(ABORT, 'stale source reached queue'); END"
            )
    replaced = False

    @event.listens_for(engine, "before_cursor_execute")
    def replace_after_image_lookup(conn, cursor, statement, parameters, context, executemany):
        nonlocal replaced
        if replaced or ("FROM games" not in statement and not statement.startswith("UPDATE images")):
            return
        replaced = True
        with SessionLocal.begin() as db:
            latest = db.get(Image, image_id)
            latest.game_id, latest.storage_path = target, new_path

    response = write_image(operation, image_id)
    assert replaced and response.status_code == (422 if queued else 409)
    assert not requests
    with SessionLocal() as db:
        assert db.query(PortraitImageGenerationJob).count() == 0
        [latest] = db.query(Image).all()
        assert latest.game_id == target and latest.storage_path == new_path
        assert latest.is_active and storage.get_full_path(new_path).is_file()


@pytest.mark.parametrize("operation", ["regenerate", "regenerate-fresh"])
def test_redraw_checks_game_owner_again_before_publish(portraits, write_image, operation):
    _, storage, requests, game, _, _ = portraits
    image_id, path = _portrait(storage, game)
    transferred = False

    def transfer(_session):
        nonlocal transferred
        if transferred or ("/v1/images/edits" if operation == "regenerate" else "/v1/images/generations") not in requests:
            return
        transferred = True
        with SessionLocal.begin() as db:
            db.get(Game, game).user_id = 2

    event.listen(SessionLocal, "after_commit", transfer)
    try:
        response = write_image(operation, image_id)
    finally:
        event.remove(SessionLocal, "after_commit", transfer)
    assert transferred and response.status_code == 409
    with SessionLocal() as db:
        [live] = db.query(Image).filter_by(is_active=True).all()
        assert live.image_id == image_id and storage.get_full_path(path).is_file()
    assert requests.count(("/v1/images/edits" if operation == "regenerate" else "/v1/images/generations")) == 1


def test_legacy_unowned_image_still_allows_authenticated_delete(portraits, write_image):
    _, storage, _, game, _, _ = portraits
    image_id, _ = _portrait(storage, game)
    with SessionLocal.begin() as db:
        db.get(Game, game).user_id = None
    assert write_image("delete", image_id, actor=None).status_code == 401
    assert write_image("delete", image_id).status_code == 200


def test_image_details_follow_the_current_gallery(portraits, write_image):
    _, storage, requests, game, _, _ = portraits
    image_id, _ = _portrait(storage, game)

    def read(actor):
        return write_image("read", image_id, actor=actor)

    assert read(None).status_code == 401
    assert read(2).status_code == 404
    response = read(1)
    assert response.status_code == 200
    assert response.json()["image_id"] == image_id
    assert write_image("delete", image_id).status_code == 200
    assert read(1).status_code == 404
    assert not requests
