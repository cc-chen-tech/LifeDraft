"""Real collection routes and SQLite. Only the external image model is replaced."""

import io
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image as PillowImage

from config.settings import settings
from src.api.deps import get_current_user_optional
from src.api.routers import collection
from src.api.services.session_service import session_service
from src.database.models import Game, SessionLocal, User
from src.game.game_loop import GameLoop
from src.game.state import PlayerState


@pytest.fixture
def panel(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    state = PlayerState(
        player_name="主角",
        week=2,
        age=25,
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
