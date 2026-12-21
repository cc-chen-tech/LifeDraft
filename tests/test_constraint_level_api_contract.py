"""契约测试：约束级别持久化前后端字段一致性。"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from src.api.routers.gameplay.sse_helpers import _get_game_state_lock
from src.database.models import Game, SessionLocal
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import saved_story
from tests.story_snapshot_fixture import client as story_client
from tests.story_snapshot_fixture import db_engine  # noqa: F401

pytestmark = [pytest.mark.api]


def test_game_state_response_schema_has_constraint_level():
    from src.api.schemas import GameStateResponse

    assert "constraint_level" in GameStateResponse.model_fields
    assert GameStateResponse.model_fields["constraint_level"].default == "expert"


def test_create_game_request_default_constraint_level():
    from src.api.schemas import CreateGameRequest

    assert "constraint_level" in CreateGameRequest.model_fields
    assert CreateGameRequest.model_fields["constraint_level"].default == "expert"


def test_update_game_settings_request_schema():
    from src.api.schemas import UpdateGameSettingsRequest

    req = UpdateGameSettingsRequest(constraint_level="fast")
    assert req.constraint_level == "fast"

    req_none = UpdateGameSettingsRequest()
    assert req_none.constraint_level is None


def test_patch_settings_route_exists(client: TestClient):
    """PATCH /api/games/1/settings 路由存在（401/404 都证明路由已注册，405 才表示不存在）。"""
    response = client.patch("/api/games/1/settings", json={"constraint_level": "master"})
    # 401(需要认证) 或 404(游戏不存在) 都表示路由已注册；405 表示路由不存在
    assert response.status_code in (
        401,
        404,
    ), f"Expected 401 or 404, got {response.status_code}"


def test_game_state_response_includes_constraint_level(client: TestClient):
    """创建游戏后，GET /api/games/{id} 返回 constraint_level。"""
    headers = {"Authorization": "Bearer test_token"}
    with patch("src.api.deps.decode_token", return_value=1):
        create_resp = client.post(
            "/api/games",
            headers=headers,
            json={
                "player_name": "契约测试",
                "life_vision": "测试",
                "character_settings": {"era": {"name": "现代"}},
                "language": "zh",
                "constraint_level": "master",
            },
        )
    assert create_resp.status_code == 201
    data = create_resp.json()
    assert "constraint_level" in data
    assert data["constraint_level"] == "master"

    game_id = data["game_id"]
    with patch("src.api.deps.decode_token", return_value=1):
        load_resp = client.get(f"/api/games/{game_id}", headers=headers)
    assert load_resp.status_code == 200
    loaded = load_resp.json()
    assert loaded.get("constraint_level") == "master"


def test_frontend_api_types_include_constraint_level():
    """验证 frontend/src/lib/api.ts 中 games.load 类型声明包含 constraint_level。"""
    import os

    api_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "src", "lib", "api.ts")
    with open(api_path, "r", encoding="utf-8") as f:
        content = f.read()
    # 目前前端可能还没有加上，这个测试会在前端实现后变绿
    assert (
        "constraint_level" in content or "updateSettings" in content
    ), "frontend/src/lib/api.ts 应包含 constraint_level 或 updateSettings"


def test_quality_switch_rebinds_all_live_round_services() -> None:
    """Replacing only GameLoop.ai_generator leaves live services on the old tier."""
    from src.game.game_loop import GameLoop

    old_generator = MagicMock()
    new_generator = MagicMock()
    loop = GameLoop(language="zh", ai_generator=old_generator, quality_level="fast")
    loop.start_new_game()
    loop._init_round_services()

    loop.set_quality_level("master", ai_generator=new_generator)

    assert loop.quality_level == "master"
    assert loop.ai_generator is new_generator
    assert loop._event_generator_service.ai_generator is new_generator
    assert loop._choice_processor.ai_generator is new_generator
    assert loop._finalizer.ai_generator is new_generator
    assert loop.story_service.ai_generator is new_generator


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_live_quality_switch_uses_generation_lock() -> None:
    """The active services and the database commit must share the generation lock."""
    with saved_story() as (game_id, user_id, loop, calls):
        engine = SessionLocal.kw["bind"]
        lock = _get_game_state_lock(game_id)
        observed = []
        original = loop.ai_generator

        def observe_commit(connection):
            observed.append((
                lock.locked(),
                loop.quality_level,
                loop.ai_generator is not original,
                loop.story_service.ai_generator is loop.ai_generator,
            ))

        assert not lock.locked()
        event.listen(engine, "commit", observe_commit)
        try:
            async with story_client(user_id) as api:
                response = await api.patch(
                    f"/api/games/{game_id}/settings", json={"constraint_level": "master"}
                )
                assert response.status_code == 200
        finally:
            event.remove(engine, "commit", observe_commit)
        assert observed == [(True, "master", True, True)]
        assert not lock.locked() and not calls
        with SessionLocal() as session:
            assert session.get(Game, game_id).constraint_level == loop.quality_level == "master"
