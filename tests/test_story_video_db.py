from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.api.deps import create_token, get_session
from src.api.routers.story_video import router
from src.database.models import Base, Game, GameState, User

pytestmark = pytest.mark.unit


def test_member_video_access_scene_identity_and_daily_quota(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'video.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        member = User(private_id=uuid4().hex, public_id="MEMBER01")
        guest = User(private_id=uuid4().hex, public_id="GUEST001")
        db.add_all([member, guest])
        db.flush()
        member_id, guest_id = member.user_id, guest.user_id
        game = Game(user_id=member_id)
        guest_game = Game(user_id=guest_id)
        db.add_all([game, guest_game])
        db.flush()
        game_id, guest_game_id = game.game_id, guest_game.game_id
        db.add(GameState(
            game_id=game_id, week=1, age=20,
            state_json={
                "timeline": {"current_date": "1900-01-01"},
                "current_event_data": {
                    "event_id": "current", "revision": 2,
                    "event_description": "A train crosses the bridge.",
                    "options": [{}, {}],
                },
            },
        ))
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.setenv("STORY_VIDEO_MEMBER_PUBLIC_IDS", "MEMBER01")
    monkeypatch.setenv("STORY_VIDEO_MINIMAX_API_KEY", "contract-test")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session
    client = TestClient(app)
    member_auth = {"Authorization": f"Bearer {create_token(member_id)}"}
    guest_auth = {"Authorization": f"Bearer {create_token(guest_id)}"}
    scene = {"event_id": "current", "revision": 2}
    path = f"/{game_id}"

    monkeypatch.delenv("ENABLE_STORY_VIDEO", raising=False)
    assert client.get(path, headers=member_auth).json()["enabled"] is False
    assert client.post(path, json=scene, headers=member_auth).status_code == 503

    monkeypatch.setenv("ENABLE_STORY_VIDEO", "true")
    assert client.get(path, headers=member_auth).json()["enabled"] is True
    assert client.get(path).status_code == 401
    assert client.get(path, headers=guest_auth).status_code == 404
    assert client.post(f"/{guest_game_id}", json=scene, headers=guest_auth).status_code == 403
    assert client.get(path, headers=member_auth).json()["job"] is None
    assert client.post(path, json={**scene, "revision": 1}, headers=member_auth).status_code == 409

    # Exercise the real API routes and SQLite reservation against the V2 wire contract.
    monkeypatch.delenv("STORY_VIDEO_MINIMAX_API_KEY")
    monkeypatch.setenv("MINIMAX_API_KEY", "shared-contract-key")
    monkeypatch.setenv("STORY_VIDEO_MINIMAX_BASE_URL", "https://api.minimaxi.com")
    submitted = []
    clip_url = "https://example.com/clip.mp4"

    def provider_request(method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer shared-contract-key"
        if method == "POST":
            assert url == "https://api.minimaxi.com/v2/video_generation"
            payload = kwargs["json"]
            assert payload["model"] == "MiniMax-H3"
            assert (payload["duration"], payload["resolution"], payload["ratio"]) == (6, "768P", "16:9")
            item, = payload["content"]
            assert item["type"] == "text" and "train crosses the bridge" in item["text"]
            submitted.append(payload)
            body = {"task_id": "424010985738629"}
        else:
            assert (method, url) == ("GET", "https://api.minimaxi.com/v2/query/video_generation/424010985738629")
            body = {"task": {"id": "424010985738629", "status": "succeeded", "content": {"url": clip_url}}}
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", provider_request)
    for _ in range(2):
        assert client.post(path, json=scene, headers=member_auth).json()["job"]["status"] == "processing"
    assert len(submitted) == 1
    job = client.get(path, headers=member_auth).json()["job"]
    assert job["status"] == "ready"
    assert job["playback_url"] == clip_url
    assert client.get(path, headers=member_auth).json()["daily_limit_reached"] is True
    with Session(engine) as db:
        snapshot = db.query(GameState).filter_by(game_id=game_id).one()
        snapshot.state_json = {
            **snapshot.state_json,
            "current_event_data": {**snapshot.state_json["current_event_data"], "revision": 3},
        }
        db.commit()
    assert client.post(path, json={**scene, "revision": 3}, headers=member_auth).status_code == 429

    monkeypatch.setenv("ENABLE_STORY_VIDEO", "false")
    assert client.get(path, headers=member_auth).json()["job"] is None
    assert client.post(path, json=scene, headers=member_auth).status_code == 503

    monkeypatch.setenv("ENABLE_STORY_VIDEO", "true")
    monkeypatch.delenv("MINIMAX_API_KEY")
    assert client.post(path, json=scene, headers=member_auth).status_code == 503
    monkeypatch.delenv("STORY_VIDEO_MEMBER_PUBLIC_IDS")
    assert client.get(path, headers=member_auth).json()["job"] is None
