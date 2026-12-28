"""Tests for collection API endpoints.

This module provides comprehensive API endpoint tests for the collection router,
including authentication, authorization, and error handling scenarios.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# API tests - collection endpoints
pytestmark = pytest.mark.api

from src.api.deps import get_current_user_optional  # noqa: E402
from src.api.routers.collection import router  # noqa: E402
from src.game.state import PlayerState  # noqa: E402
from tests import collection_panel  # noqa: E402
from src.ai.image_client import ImageClient  # noqa: E402


panel = collection_panel.panel


@pytest.fixture
def app():
    """Create test app with collection router."""
    app = FastAPI()
    app.include_router(router, prefix="/collection")
    return app


@pytest.fixture
def client(app):
    """Create test client."""
    return TestClient(app)


# ==================== GET /{game_id} Tests ====================


class TestGetCollection:
    """Tests for GET /{game_id} - get collection list endpoint."""

    def test_get_collection_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.get("/collection/1")
        assert response.status_code == 401
        assert "未登录" in response.json()["detail"]

    def test_get_collection_success(self, panel):
        client, base, _, game_id = panel
        response = client.get(base)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["game_id"] == game_id
        assert result["pending_images"] == []
        for group, expected in (
            ("characters", ["主角", "小林", "小王"]),
            ("items", ["铜镜"]),
            ("landmarks", ["旧桥"]),
        ):
            assert [row["name"] for row in result[group]] == expected
            assert result[f"total_{group}"] == len(expected)

    def test_get_collection_empty(self, panel):
        client, base, state, _ = panel
        state.characters.clear()
        state.items.clear()
        state.landmarks.clear()
        state.player_name = ""
        response = client.get(base)
        assert response.status_code == 200, response.text
        result = response.json()
        for group in ("characters", "items", "landmarks"):
            assert result[group] == []
            assert result[f"total_{group}"] == 0
        assert result["pending_images"] == []


# ==================== GET /{game_id}/details Tests ====================


class TestGetCollectionDetails:
    """Tests for GET /{game_id}/details endpoint."""

    def test_get_collection_details_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.get("/collection/1/details")
        assert response.status_code == 401


# ==================== POST Generate Image Tests ====================


class TestGenerateCharacterImage:
    """Tests for POST /{game_id}/characters/{name}/generate-image endpoint."""

    def test_generate_character_image_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.post("/collection/1/characters/TestChar/generate-image")
        assert response.status_code == 401

    def test_generate_character_image_not_found(self, panel):
        client, base, _, _ = panel
        assert client.post(f"{base}/characters/NotExist/generate-image").status_code == 404

    def test_generate_character_image_success(self, panel, monkeypatch):
        client, base, _, _ = panel
        monkeypatch.setattr(ImageClient, "generate_appearance_anchor", lambda *a, **kw: {})
        monkeypatch.setattr(
            ImageClient, "generate_character_images", lambda *a, **kw: ([(collection_panel.image_bytes(), "portrait")], None)
        )
        response = client.post(f"{base}/characters/小林/generate-image")
        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["data"]["image_id"] > 0


class TestGenerateItemImage:
    """Tests for POST /{game_id}/items/{item_name}/generate-image endpoint."""

    def test_generate_item_image_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.post("/collection/1/items/TestItem/generate-image")
        assert response.status_code == 401

    def test_generate_item_image_not_found(self, panel):
        client, base, _, _ = panel
        assert client.post(f"{base}/items/NotExist/generate-image").status_code == 404


# ==================== POST Description Generation Tests ====================


class TestGenerateCharacterDescription:
    """Tests for POST /{game_id}/characters/{name}/generate-description endpoint."""

    def test_generate_character_description_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.post("/collection/1/characters/TestChar/generate-description")
        assert response.status_code == 401

    def test_generate_character_description_already_exists(self, panel):
        client, base, _, _ = panel
        response = client.post(f"{base}/characters/小林/generate-description")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "已存在" in data["message"]


# ==================== Error Scenarios Tests ====================


class TestCollectionErrorScenarios:
    """Tests for various error scenarios in collection endpoints."""

    @patch("src.api.routers.collection.session_service")
    def test_invalid_game_id_format(self, mock_session_service, client):
        """Test that invalid game_id returns appropriate error."""
        response = client.get("/collection/invalid")
        assert response.status_code == 422

    def test_permission_denied_error(self, panel):
        client, base, state, _ = panel
        state.characters["小林"]["affinity"] = 30
        response = client.post(f"{base}/characters/小林/regenerate-image", json={"feedback": "test"})
        assert response.status_code == 403


# ==================== Recognize Entities Tests ====================


class TestRecognizeEntities:
    """Tests for POST /{game_id}/recognize-entities endpoint."""

    def test_recognize_entities_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.post(
            "/collection/1/recognize-entities",
            json={"entity_types": ["item"], "min_appearances": 3},
        )
        assert response.status_code == 401

    def test_eligible_recognition_characters_accepts_legacy_relationships_list(self):
        """旧 relationships list 中的人物应进入识别候选集."""
        from src.api.routers.collection import _build_eligible_recognition_characters

        mock_state = MagicMock()
        mock_state.character_settings = {
            "player_name": "林舟",
            "relationships": [
                {"name": "陆昊然", "role": "导师"},
                {"name": "陈晓雨", "role": "同期好友"},
            ],
            "family": {"family_members": []},
        }
        mock_state.relationships = {}
        mock_state.round_history = []
        mock_state.current_event_data = {}
        mock_state.pending_storylines = []
        mock_state.foreshadowing_seeds = []
        mock_state.character_habits = []
        mock_state.character_arc_state = {}
        mock_state.world_breathing_events = []
        mock_state.player_name = "林舟"

        names = _build_eligible_recognition_characters(mock_state)

        assert names == ["陆昊然", "陈晓雨"]


# ==================== Add Entities Tests ====================


class TestAddEntities:
    """Tests for POST /{game_id}/add-entities endpoint."""

    def test_add_entities_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.post(
            "/collection/1/add-entities",
            json={"items": [], "characters": [], "landmarks": []},
        )
        assert response.status_code == 401


class TestManualCollectionEntityCreation:
    """Tests for manually creating collection people and landmarks."""

    @pytest.mark.parametrize(
        "path",
        [
            "/collection/1/characters/create",
            "/collection/1/landmarks/create",
        ],
    )
    def test_manual_entity_creation_requires_authentication(self, client, path):
        response = client.post(path, json={"name": "陈舟"})
        assert response.status_code == 401

    @pytest.mark.parametrize(("kind", "name"), [("character", "陈舟"), ("landmark", "旧书院")])
    def test_manual_entity_creation_returns_entity_and_persists_state(self, panel, kind, name):
        from src.database.singletons import get_game_db

        client, base, _, game = panel
        response = client.post(f"{base}/{kind}s/create", json={"name": name})
        assert response.status_code == 200 and response.json()["success"]
        assert response.json()[kind]["name"] == name
        assert name in get_game_db().load_game_state(game)[kind + "s"]

    def test_manual_character_creation_returns_bad_request_for_duplicate(self, panel):
        client, base, _, _ = panel
        response = client.post(f"{base}/characters/create", json={"name": "小林"})
        assert response.status_code == 400
        assert "已存在" in response.json()["detail"]

    @patch("src.api.routers.collection.session_service")
    def test_manual_landmark_creation_returns_bad_request_without_player_state(
        self, mock_session_service, app, client
    ):
        session = MagicMock()
        session.game_loop.get_state.return_value = None
        mock_session_service.get_or_restore.return_value = session
        app.dependency_overrides[get_current_user_optional] = lambda: MagicMock(user_id=7)
        try:
            response = client.post("/collection/1/landmarks/create", json={"name": "旧书院"})
            assert response.status_code == 400
            assert response.json()["detail"] == "游戏状态不存在"
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.parametrize(
        ("path", "payload", "collection_name", "entity_name"),
        [
            ("/collection/1/characters/create", {"name": "陈舟"}, "characters", "陈舟"),
            (
                "/collection/1/items/create",
                {"name": "旧怀表", "generate_description": False},
                "items",
                "旧怀表",
            ),
            ("/collection/1/landmarks/create", {"name": "旧码头"}, "landmarks", "旧码头"),
        ],
    )
    @pytest.mark.parametrize("save_failure", [False, RuntimeError("database unavailable")])
    @patch("src.api.routers.collection.get_game_db")
    @patch("src.api.routers.collection.session_service")
    @patch("src.api.routers.collection.SessionLocal")
    def test_manual_entity_creation_rolls_back_live_state_when_persistence_fails(
        self,
        mock_session_local,
        mock_session_service,
        mock_get_game_db,
        save_failure,
        path,
        payload,
        collection_name,
        entity_name,
        app,
        client,
    ):
        state = PlayerState(player_name="林舟", week=4)
        session = MagicMock()
        session.game_loop.get_state.return_value = state
        mock_session_service.get_or_restore.return_value = session
        mock_session_local.return_value = MagicMock()
        if isinstance(save_failure, Exception):
            mock_get_game_db.return_value.save_game_progress.side_effect = save_failure
        else:
            mock_get_game_db.return_value.save_game_progress.return_value = save_failure
        app.dependency_overrides[get_current_user_optional] = lambda: MagicMock(user_id=7)

        try:
            response = client.post(path, json=payload)

            assert response.status_code == 500
            assert "保存" in response.json()["detail"]
            assert entity_name not in getattr(state, collection_name)
            if collection_name == "characters":
                assert entity_name not in state.relationships
        finally:
            app.dependency_overrides.clear()


# ==================== Delete Endpoints Tests ====================


class TestDeleteItem:
    """Tests for DELETE /{game_id}/items/{item_name} endpoint."""

    def test_delete_item_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.delete("/collection/1/items/TestItem")
        assert response.status_code == 401

    def test_delete_item_not_found(self, panel):
        client, base, _, _ = panel
        assert client.delete(f"{base}/items/NotExist").status_code == 404


class TestDeleteCharacter:
    """Tests for DELETE /{game_id}/characters/{character_name} endpoint."""

    def test_delete_character_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.delete("/collection/1/characters/TestChar")
        assert response.status_code == 401


class TestDeleteLandmark:
    """Tests for DELETE /{game_id}/landmarks/{landmark_name} endpoint."""

    def test_delete_landmark_unauthorized(self, client):
        """Test that unauthenticated requests return 401."""
        response = client.delete("/collection/1/landmarks/TestLandmark")
        assert response.status_code == 401


@pytest.mark.parametrize(
    ("path", "state_data", "collection_name", "entity_name"),
    [
        (
            "/collection/1/characters/%E9%99%88%E8%88%9F",
            {
                "player_name": "林舟",
                "week": 4,
                "characters": {"陈舟": {"name": "陈舟", "affinity": 73}},
                "relationships": {"陈舟": 73},
            },
            "characters",
            "陈舟",
        ),
        (
            "/collection/1/items/%E6%97%A7%E6%80%80%E8%A1%A8",
            {"player_name": "林舟", "week": 4, "items": {"旧怀表": {"name": "旧怀表"}}},
            "items",
            "旧怀表",
        ),
        (
            "/collection/1/landmarks/%E6%97%A7%E7%A0%81%E5%A4%B4",
            {"player_name": "林舟", "week": 4, "landmarks": {"旧码头": {"name": "旧码头"}}},
            "landmarks",
            "旧码头",
        ),
    ],
)
@pytest.mark.parametrize("save_failure", [False, RuntimeError("database unavailable")])
@patch("src.api.routers.collection.get_game_db")
@patch("src.api.routers.collection.session_service")
@patch("src.api.routers.collection.SessionLocal")
def test_manual_entity_deletion_rolls_back_live_state_when_persistence_fails(
    mock_session_local,
    mock_session_service,
    mock_get_game_db,
    save_failure,
    path,
    state_data,
    collection_name,
    entity_name,
    app,
    client,
):
    state = PlayerState.from_dict(state_data)
    session = MagicMock()
    session.game_loop.get_state.return_value = state
    mock_session_service.get_or_restore.return_value = session
    mock_session_local.return_value = MagicMock()
    if isinstance(save_failure, Exception):
        mock_get_game_db.return_value.save_game_progress.side_effect = save_failure
    else:
        mock_get_game_db.return_value.save_game_progress.return_value = save_failure
    app.dependency_overrides[get_current_user_optional] = lambda: MagicMock(user_id=7)

    try:
        response = client.delete(path)

        assert response.status_code == 500
        assert "保存" in response.json()["detail"]
        assert entity_name in getattr(state, collection_name)
        if collection_name == "characters":
            assert state.relationships[entity_name] == 73
    finally:
        app.dependency_overrides.clear()
