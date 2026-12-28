"""Real collection routes and SQLite. Only the external image model is replaced."""

import io
import threading
import time
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image as PillowImage

from config.settings import settings
from src.ai.image_client import ImageClient
from src.api.deps import get_current_user_optional
from src.api.routers import collection
from src.api.services.session_service import session_service
from src.database.models import Game, GameState, Image, SessionLocal, User
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.collection_service import CollectionService, EntityNotFoundError


@pytest.fixture
def panel(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    state = PlayerState(
        player_name="主角", week=2, age=25,
        characters={"小林": {"name": "小林", "role": "画师"}, "小王": {"name": "小王"}},
        items={"铜镜": {"name": "铜镜"}},
        landmarks={"旧桥": {"name": "旧桥"}},
    )
    with SessionLocal() as db:
        user = User(private_id=uuid4().hex, public_id=uuid4().hex[:8])
        game = Game(user=user, language="zh", initial_state=state.to_dict())
        db.add(game)
        db.commit()
        game_id, user_id = game.game_id, user.user_id
    loop = GameLoop(language="zh")
    loop.player_state = state
    session_service.put(game_id, loop, user_id=user_id, language="zh")
    app = FastAPI()
    app.include_router(collection.router, prefix="/collection")
    app.dependency_overrides[get_current_user_optional] = lambda: user_id
    try:
        with TestClient(app) as client:
            yield client, f"/collection/{game_id}", state, game_id
    finally:
        session_service.remove(game_id, user_id=user_id)


def image_bytes():
    output = io.BytesIO()
    PillowImage.new("RGB", (16, 16), color="blue").save(output, "PNG")
    return output.getvalue()


def wait_result(client, base, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"{base}/image-jobs/{job_id}")
        assert response.status_code == 200, response.text
        result = response.json()
        if result["status"] not in ("running", "queued"):
            return result
        time.sleep(0.025)
    pytest.fail("collection image job did not finish")


def test_portrait_does_not_block_delete_or_run_twice(panel, monkeypatch):
    client, base, _, game_id = panel
    started, release = threading.Event(), threading.Event()
    renders = []

    def slow_provider(self, **request):
        renders.append(request["name"])
        started.set()
        assert release.wait(4), "the HTTP response waited for the provider"
        return [(image_bytes(), "portrait")], None

    monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
    monkeypatch.setattr(ImageClient, "generate_character_images", slow_provider)
    path = f"{base}/characters/小林/generate-image"
    headers = {"Prefer": "respond-async", "X-Operation-ID": uuid4().hex}
    try:
        accepted = client.post(path, headers=headers)
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["data"]["job_id"]
        assert started.wait(2)
        duplicate = client.post(path, headers={"Prefer": "respond-async"})
        assert duplicate.json()["data"]["job_id"] == job_id
        assert client.delete(f"{base}/characters/小王").status_code == 200
        details = client.get(f"{base}/details").json()
        assert [c["name"] for c in details["characters"]] == ["主角", "小林"]
        assert details["pending_images"][0]["job_id"] == job_id
    finally:
        release.set()

    result = wait_result(client, base, job_id)
    assert result["status"] == "succeeded", result
    assert client.post(path, headers=headers).json()["data"]["job_id"] == job_id
    assert renders == ["小林"]
    refreshed = client.get(f"{base}/details").json()
    assert not refreshed["pending_images"]
    assert refreshed["characters"][1]["image_url"].startswith("/api/images/file/")
    with SessionLocal() as db:
        saved = db.query(GameState).filter_by(game_id=game_id).order_by(GameState.state_id.desc()).first()
        assert "小王" not in saved.state_json["characters"]
        assert db.query(Image).filter_by(game_id=game_id, is_active=True).count() == 1


def test_landmark_uses_real_location_image_and_removes_both_historical_types(panel):
    client, base, _, game_id = panel
    with SessionLocal() as db:
        for image_type in ("landmark", "location", "item"):
            db.add(Image(game_id=game_id, image_type=image_type, entity_name="旧桥",
                         prompt_text="bridge", storage_path=f"{game_id}/{image_type}/bridge.jpg"))
        db.commit()
    details = client.get(f"{base}/details").json()
    assert details["landmarks"][0]["image_url"].endswith("/location/bridge.jpg")
    assert client.delete(f"{base}/landmarks/旧桥").status_code == 200
    with SessionLocal() as db:
        rows = db.query(Image).filter_by(game_id=game_id).all()
        assert [row.image_type for row in rows] == ["item"]


def test_only_visible_character_can_generate_and_redraw_uses_its_own_image(panel):
    _, _, state, game_id = panel
    state.character_settings = {"relationships": [{"name": "旧友", "relationship": "师姐"}]}
    with SessionLocal() as db:
        service = CollectionService(db)
        assert service.get_character_info_for_image("旧友", state).description == "师姐"
        service.validate_character_for_regenerate("旧友", state)
        assert "画师" in service.get_character_info_for_image("小林", state).description
        old = Image(game_id=game_id, image_type="character", entity_name="小王",
                    prompt_text="portrait", storage_path="missing.jpg")
        db.add(old)
        db.commit()
        with pytest.raises(EntityNotFoundError):
            service.regenerate_character_image(game_id, "小林", "长发", old.image_id)
        with pytest.raises(EntityNotFoundError):
            service.generate_character_image(game_id, "已删除", state)


@pytest.mark.parametrize(("plural", "name", "provider"), [
    ("items", "铜镜", "generate_item_image"),
    ("landmarks", "旧桥", "generate_location_image"),
])
def test_slow_result_cannot_reattach_after_delete_and_recreate(panel, monkeypatch, plural, name, provider):
    client, base, _, game_id = panel
    started, release = threading.Event(), threading.Event()

    def slow_provider(self, **kwargs):
        started.set()
        assert release.wait(4)
        return image_bytes(), "delayed"

    monkeypatch.setattr(ImageClient, provider, slow_provider)
    try:
        response = client.post(f"{base}/{plural}/{name}/generate-image",
                               headers={"Prefer": "respond-async"})
        assert response.status_code == 202
        job_id = response.json()["data"]["job_id"]
        assert started.wait(2)
        assert client.delete(f"{base}/{plural}/{name}").status_code == 200
        assert client.post(f"{base}/{plural}/create", json={"name": name}).status_code == 200
    finally:
        release.set()

    assert wait_result(client, base, job_id)["status"] == "cancelled"
    assert client.get(f"{base}/details").json()[plural][0]["image_generated"] is False
    with SessionLocal() as db:
        assert not db.query(Image).filter_by(game_id=game_id, is_active=True).count()


@pytest.mark.parametrize("path", ["items/铜镜", "landmarks/旧桥"])
def test_edit_during_image_job_does_not_overwrite_the_live_save(panel, monkeypatch, path):
    client, base, state, game_id = panel
    plural, name = path.split("/")
    monkeypatch.setattr(ImageClient, "generate_item_image", lambda *a, **kw: (image_bytes(), "mirror"))
    monkeypatch.setattr(ImageClient, "generate_location_image", lambda *a, **kw: (image_bytes(), "bridge"))
    response = client.post(f"{base}/{path}/generate-image", headers={"Prefer": "respond-async"})
    assert response.status_code == 202
    job_id = response.json()["data"]["job_id"]
    assert wait_result(client, base, job_id)["status"] == "succeeded"
    item = client.get(f"{base}/details").json()[plural][0]
    assert item["name"] == name and item["image_url"] and item["image_generated"]
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=game_id).count() == 0
    assert state.characters["小林"]["role"] == "画师"


def test_failed_recognition_save_rolls_back_all_categories(panel, monkeypatch):
    client, base, state, _ = panel
    monkeypatch.setattr(collection, "_save_player_state", lambda *args: False)
    data = {"items": [{"name": "旧信", "description": "描述"}], "characters": [{"name": "周然", "description": "描述"}],
            "landmarks": [{"name": "邮局", "description": "描述"}]}
    response = client.post(f"{base}/add-entities", json=data)
    assert response.status_code == 500, response.text
    assert set(state.items) == {"铜镜"} and set(state.landmarks) == {"旧桥"}
    assert set(state.characters) == {"小林", "小王"} and "周然" not in state.relationships
