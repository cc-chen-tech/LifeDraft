"""真实 DB 集成测试 — 场景插画 SSE 推送事件

验证后台线程生成场景插画后，SSE 端点能正确推送事件到前端。

测试层: 真实 DB 集成测试 (Layer 4)
目标: 验证 后台生成→事件发布→SSE推送 链路完整
可防止: 图片生成完成但前端收不到通知，或事件格式错误
"""

from typing import Optional
import json
import os
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from jose import jwt

os.environ.setdefault("JWT_SECRET", "test-secret-for-sse-integration")

from src.api.main import app  # noqa: E402
from src.database.models import Game, SessionLocal, init_db  # noqa: E402


def _auth_headers(user_id: int = 1) -> dict:
    """生成有效的认证请求头"""
    token = jwt.encode(
        {"sub": str(user_id), "exp": datetime.utcnow() + timedelta(hours=1)},
        os.environ["JWT_SECRET"],
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _create_game(
    game_id: int,
    user_id: int = 1,
    initial_state: Optional[dict] = None,
) -> None:
    init_db()
    db = SessionLocal()
    try:
        existing = db.query(Game).filter(Game.game_id == game_id).first()
        if existing:
            existing.user_id = user_id
        else:
            db.add(
                Game(
                    game_id=game_id,
                    user_id=user_id,
                    language="zh",
                    initial_state=initial_state or {},
                )
            )
        db.commit()
    finally:
        db.close()


def _delete_game(game_id: int) -> None:
    db = SessionLocal()
    try:
        db.query(Game).filter(Game.game_id == game_id).delete()
        db.commit()
    finally:
        db.close()


@pytest.mark.integration
class TestSceneImageSSEIntegration:
    """DB 集成测试：场景插画 SSE 推送链路"""

    def test_publish_event_updates_latest_cache(self):
        """_publish_scene_image_event 应将事件写入 _scene_image_latest 缓存"""
        from src.api.routers.images import (_publish_scene_image_event,
                                            _scene_image_latest)

        game_id = 999990
        event = {
            "type": "scene_image_ready",
            "game_id": game_id,
            "round_number": 1,
            "week": 0,
            "stage": "result",
            "image_url": "/api/images/file/test.jpg",
            "scene_description": "测试场景",
            "timestamp": "2026-04-19T10:00:00",
        }
        _publish_scene_image_event(event)

        key = f"{game_id}:0:1:result"
        try:
            assert key in _scene_image_latest
            cached = _scene_image_latest[key]
            assert cached["type"] == "scene_image_ready"
            assert cached["game_id"] == game_id
            assert cached["image_url"] == "/api/images/file/test.jpg"
        finally:
            _scene_image_latest.pop(key, None)

    def test_sse_endpoint_returns_cached_event(self):
        """SSE 端点应返回 _scene_image_latest 中的缓存事件"""
        from src.api.routers.images import _scene_image_latest

        game_id = 999989
        event = {
            "type": "scene_image_ready",
            "game_id": game_id,
            "round_number": 2,
            "week": 1,
            "stage": "event",
            "image_url": "/api/images/file/event.jpg",
            "scene_description": "事件场景",
            "timestamp": "2026-04-19T10:00:00",
        }
        _scene_image_latest[f"{game_id}:1:2:event"] = event
        _create_game(game_id)

        try:
            with TestClient(app) as client:
                with client.get(
                    f"/api/images/scene/events/{game_id}?once=true", headers=_auth_headers()
                ) as response:
                    assert response.status_code == 200
                    line = response.iter_lines().__next__()
                    data = json.loads(line[6:].decode())
                    assert data["type"] == "scene_image_ready"
                    assert data["game_id"] == game_id
                    assert data["round_number"] == 2
                    assert data["week"] == 1
                    assert data["stage"] == "event"
        finally:
            _scene_image_latest.pop(f"{game_id}:1:2:event", None)
            _delete_game(game_id)

    def test_failed_event_cached_and_fetchable(self):
        """失败事件也应被缓存并能通过 SSE 获取"""
        from src.api.routers.images import (_publish_scene_image_event,
                                            _scene_image_latest)

        game_id = 999988
        event = {
            "type": "scene_image_failed",
            "game_id": game_id,
            "round_number": 0,
            "week": 0,
            "stage": "result",
            "code": "image_provider_timeout",
            "message": "图片生成服务响应超时，请稍后再试",
            "retryable": True,
            "timestamp": "2026-04-19T10:00:00",
        }
        _publish_scene_image_event(event)
        _create_game(game_id)

        key = f"{game_id}:0:0:result"
        try:
            assert key in _scene_image_latest
            assert _scene_image_latest[key]["code"] == "image_provider_timeout"

            with TestClient(app) as client:
                with client.get(
                    f"/api/images/scene/events/{game_id}?once=true", headers=_auth_headers()
                ) as response:
                    line = response.iter_lines().__next__()
                    data = json.loads(line[6:].decode())
                    assert data["type"] == "scene_image_failed"
                    assert data["message"] == "图片生成服务响应超时，请稍后再试"
                    assert data["retryable"] is True
        finally:
            _scene_image_latest.pop(key, None)
            _delete_game(game_id)

    def test_only_current_daily_slot_can_use_current_story_to_fill_a_missing_image(self, monkeypatch):
        from src.api.routers import images

        game_id = 999963
        starts = []
        monkeypatch.setattr(
            images, "_trigger_scene_generation_in_background", lambda **kw: starts.append(kw)
        )
        _create_game(game_id, initial_state={
            "current_event_data": {"story_text": "江蓝推开书店的门。"},
            "timeline": {"version": 2, "day_index": 9, "current_date": "2026-08-22"},
        })
        try:
            with TestClient(app, headers=_auth_headers()) as client:
                for week, index in ((0, 0), (1, 8), (0, 9)):
                    path = f"/api/images/scene/{game_id}/{index}?week={week}&stage=event"
                    assert client.get(path).status_code == 404
                response = client.get(f"/api/images/scene/{game_id}/9?week=1&stage=event")
                assert response.status_code == 202
            assert len(starts) == 1
            assert starts[0]["story_date"] == "2026-08-22"
            assert starts[0]["day_index"] == starts[0]["round_number"] == 9
        finally:
            _delete_game(game_id)

    def test_history_lookup_never_generates_from_the_latest_story(self, monkeypatch):
        from src.api.routers import images

        game_id = 999983
        starts = []
        monkeypatch.setattr(
            images, "_trigger_scene_generation_in_background", lambda **kw: starts.append(kw)
        )
        _create_game(game_id, initial_state={"current_event_data": {"story_text": "当前章节"}})
        try:
            with TestClient(app, headers=_auth_headers()) as client:
                for stage in ("", "&stage=result"):
                    response = client.get(
                        f"/api/images/scene/{game_id}/1?week=2&lookup_only=true{stage}"
                    )
                    assert response.status_code == 404
            assert starts == []
        finally:
            _delete_game(game_id)

    def test_scene_get_does_not_restart_cached_terminal_failure(self, monkeypatch):
        from src.api.routers import images

        game_id = 999986
        key = images._get_event_key(game_id, 2, 1, "event")
        images._scene_image_latest[key] = {
            "type": "scene_image_failed",
            "game_id": game_id,
            "week": 2,
            "round_number": 1,
            "stage": "event",
            "code": "minimax_2056",
            "message": "图片生成额度暂时不可用，请稍后再试",
            "retryable": False,
        }
        starts: list[dict[str, object]] = []
        monkeypatch.setattr(
            images,
            "_trigger_scene_generation_in_background",
            lambda **kwargs: starts.append(kwargs),
        )
        _create_game(game_id)

        try:
            with TestClient(app) as client:
                first = client.get(
                    f"/api/images/scene/{game_id}/1?week=2&stage=event",
                    headers=_auth_headers(),
                )
                second = client.get(
                    f"/api/images/scene/{game_id}/1?week=2&stage=event",
                    headers=_auth_headers(),
                )

            assert first.status_code == second.status_code == 503
            assert first.json()["detail"] == {
                "code": "minimax_2056",
                "message": "图片生成额度暂时不可用，请稍后再试",
                "retryable": False,
            }
            assert starts == []
        finally:
            images._scene_image_latest.pop(key, None)
            _delete_game(game_id)

    def test_explicit_scene_retry_clears_failure_and_starts_once(self, monkeypatch):
        from src.api.routers import images

        from src.game.story_scene_version import scene_version_key

        game_id = 999985
        story = {"event_description": "林见微在雨夜追查线索。"}
        source_key = scene_version_key(story, None)
        key = images._get_event_key(game_id, 2, 1, "event", source_key)
        images._scene_image_latest[key] = {
            "type": "scene_image_failed",
            "_source_key": source_key,
            "game_id": game_id,
            "week": 2,
            "round_number": 1,
            "stage": "event",
            "code": "minimax_2056",
            "message": "图片生成额度暂时不可用，请稍后再试",
            "retryable": False,
        }
        starts: list[dict[str, object]] = []
        monkeypatch.setattr(
            images,
            "_trigger_scene_generation_in_background",
            lambda **kwargs: starts.append(kwargs),
        )
        _create_game(
            game_id,
            initial_state={
                "player_name": "林见微",
                "week": 2, "current_round": 1,
                "current_event_data": story,
                "character_settings": {"identity": {"name": "林见微"}},
            },
        )

        try:
            with TestClient(app) as client:
                response = client.get(
                    f"/api/images/scene/{game_id}/1?week=2&stage=event&retry=true",
                    headers=_auth_headers(),
                )

            assert response.status_code == 202
            assert len(starts) == 1 and starts[0]["source_key"] == source_key
            assert key not in images._scene_image_latest
        finally:
            images._scene_image_latest.pop(key, None)
            _delete_game(game_id)

    def test_publish_from_thread_reaches_sse(self):
        """模拟后台线程发布事件，验证 SSE 端点能获取到"""
        from src.api.routers.images import (_publish_scene_image_event,
                                            _scene_image_latest)

        game_id = 999987
        # 模拟后台线程发布成功事件（与 _trigger_scene_generation_in_background 中调用一致）
        _publish_scene_image_event(
            {
                "type": "scene_image_ready",
                "game_id": game_id,
                "round_number": 0,
                "week": 0,
                "stage": "result",
                "image_url": "/api/images/file/generated.jpg",
                "scene_description": "后台生成的场景",
                "timestamp": "2026-04-19T10:00:00",
            }
        )
        _create_game(game_id)

        key = f"{game_id}:0:0:result"
        try:
            assert key in _scene_image_latest

            with TestClient(app) as client:
                with client.get(
                    f"/api/images/scene/events/{game_id}?once=true", headers=_auth_headers()
                ) as response:
                    line = response.iter_lines().__next__()
                    data = json.loads(line[6:].decode())
                    assert data["type"] == "scene_image_ready"
                    assert data["image_url"] == "/api/images/file/generated.jpg"
        finally:
            _scene_image_latest.pop(key, None)
            _delete_game(game_id)

    def test_event_key_format_consistency(self):
        """事件缓存键应使用统一格式 {game_id}:{week}:{round_number}:{stage}"""
        from src.api.routers.images import (_get_event_key,
                                            _publish_scene_image_event,
                                            _scene_image_latest)

        game_id = 999987
        event = {
            "type": "scene_image_ready",
            "game_id": game_id,
            "round_number": 3,
            "week": 2,
            "stage": "result",
            "image_url": "/test.jpg",
            "scene_description": "测试",
            "timestamp": "2026-04-19T10:00:00",
        }
        _publish_scene_image_event(event)

        expected_key = _get_event_key(game_id, 2, 3, "result")
        try:
            assert expected_key in _scene_image_latest
            assert expected_key == f"{game_id}:2:3:result"
        finally:
            _scene_image_latest.pop(expected_key, None)


@pytest.mark.parametrize("changed", ["story", "reference", "gallery"])
def test_scene_review_replays_until_input_changes(monkeypatch, changed):
    from threading import Event

    from src.ai.image_exceptions import ImageProviderError
    from src.api.routers import images
    from src.services.image import ImageProviderServiceError

    game_id = 999984
    key = images._get_event_key(game_id, 2, 1, "event")
    calls = []
    published = Event()
    original_publish = images._publish_scene_image_event

    def publish(event):
        original_publish(event)
        published.set()

    class RejectScene:
        def __init__(self, db):
            pass

        def generate_round_scene_image(self, **kwargs):
            calls.append(kwargs)
            raise ImageProviderServiceError.from_provider(ImageProviderError(
                code="image_content_rejected", category="invalid_request", retryable=False,
                public_message="请调整场景描述或更换参考图后再生成。",
            ))

    def choose_portrait(version=1):
        with SessionLocal.begin() as db:
            db.query(images.ImageModel).filter_by(
                game_id=game_id, entity_key="player_main",
            ).update({"is_active": False})
            image = images.ImageModel(
                game_id=game_id, image_type="character", entity_key="player_main",
                entity_name="林岚", is_active=True, is_primary=True,
                storage_path=f"{game_id}/character/portrait-{version}.png", prompt_text="portrait",
            )
            db.add(image)
            db.flush()
            return image.image_id

    monkeypatch.setattr(images, "ImageService", RejectScene)
    monkeypatch.setattr(images, "_publish_scene_image_event", publish)
    slot = {"week": 2, "current_round": 1}
    _create_game(game_id, initial_state={**slot, "current_event_data": {"story_text": "原场景"}})
    path = f"/api/images/scene/{game_id}/1?week=2&stage=event"
    try:
        selected_id = choose_portrait()
        with TestClient(app, headers=_auth_headers()) as client:
            assert client.get(path).status_code == 202
            assert published.wait(3)
            for url in (path, path + "&retry=true"):
                response = client.get(url)
                assert response.status_code == 422
                assert response.json()["detail"]["retryable"] is False
                assert response.json()["detail"]["code"] == "image_content_rejected"
            event = client.get(f"/api/images/scene/events/{game_id}?once=true")
            assert "image_content_rejected" in event.text and "_input_digest" not in event.text
            assert json.loads(event.text.removeprefix("data: "))["player_image_id"] == selected_id
            assert len(calls) == 1

            if changed == "story":
                with SessionLocal() as db:
                    db.get(Game, game_id).initial_state = {
                        **slot, "current_event_data": {"story_text": "新的公园场景"}
                    }
                    db.commit()
            elif changed == "gallery":
                with SessionLocal() as db:
                    db.add(images.ImageModel(game_id=game_id, image_type="location", entity_name="原场景",
                                             prompt_text="scene", storage_path="reference.png", is_active=True))
                    db.commit()
            else:
                assert choose_portrait(2) != selected_id
            published.clear()
            assert client.get(path).status_code == 202
            assert published.wait(3)
            assert len(calls) == 2
            assert (calls[-1]["source_key"] != calls[0]["source_key"]) == (changed == "story")
            if changed == "gallery":
                assert calls[-1]["player_image_id"] == calls[0]["player_image_id"]
            else:
                assert calls[-1]["story_text"] != calls[0]["story_text"] or calls[-1]["player_image_id"] != calls[0]["player_image_id"]
    finally:
        with images._scene_image_state_lock:
            for cached_key in list(images._scene_image_latest):
                if cached_key == key or cached_key.startswith(key + ":"):
                    images._scene_image_latest.pop(cached_key, None)
                    images._scene_image_published_at.pop(cached_key, None)
        with SessionLocal.begin() as db:
            db.query(images.ImageModel).filter_by(game_id=game_id).delete()
        _delete_game(game_id)
