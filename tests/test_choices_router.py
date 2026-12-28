"""Tests for choices router - 选择处理路由测试"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from src.api.routers.gameplay.choices import (_require_session,
                                              _restore_current_event_if_needed,
                                              router)

pytestmark = [pytest.mark.api]


@pytest.fixture
def app():
    """Create test FastAPI app"""
    app = FastAPI()
    app.include_router(router, prefix="/games")
    return app


@pytest.fixture
def client(app):
    """Create test client"""
    return TestClient(app)


class TestRequireSession:
    """测试会话获取"""

    @patch("src.api.deps.session_service")
    def test_require_session_returns_session(self, mock_service):
        """测试获取会话"""
        mock_session = MagicMock()
        mock_service.get_or_restore.return_value = mock_session

        result = _require_session(1, None)

        assert result == mock_session
        mock_service.get_or_restore.assert_called_once_with(1, None)

    @patch("src.api.deps.session_service")
    def test_require_session_with_user_id(self, mock_service):
        """测试带用户ID获取会话"""
        mock_session = MagicMock()
        mock_service.get_or_restore.return_value = mock_session

        result = _require_session(1, 42)

        assert result == mock_session
        mock_service.get_or_restore.assert_called_once_with(1, 42)


class TestRestoreCurrentEventIfNeeded:
    """测试恢复当前事件"""

    def test_returns_true_if_event_exists(self):
        """测试事件已存在时返回True"""
        mock_game_loop = MagicMock()
        mock_game_loop.current_event = MagicMock()

        result = _restore_current_event_if_needed(mock_game_loop, 1, None)

        assert result is True

    @patch("src.api.routers.gameplay.choices.get_db")
    def test_raises_if_no_event_and_no_history(self, mock_get_db):
        """测试无事件且无历史时抛出异常"""
        mock_game_loop = MagicMock()
        mock_game_loop.current_event = None

        mock_db = MagicMock()
        mock_db.load_saved_game.return_value = None
        mock_get_db.return_value = mock_db

        with pytest.raises(HTTPException) as exc_info:
            _restore_current_event_if_needed(mock_game_loop, 1, None)

        assert exc_info.value.status_code == 400

    @patch("src.api.routers.gameplay.choices.get_db")
    def test_raises_choice_already_processed(self, mock_get_db):
        """测试选择已处理时抛出异常"""
        mock_game_loop = MagicMock()
        mock_game_loop.current_event = None

        mock_db = MagicMock()
        mock_db.load_saved_game.return_value = {"round_history": [{"round": 1}]}  # 有历史记录
        mock_get_db.return_value = mock_db

        with pytest.raises(HTTPException) as exc_info:
            _restore_current_event_if_needed(mock_game_loop, 1, None)

        assert exc_info.value.status_code == 400
        assert "choice_already_processed" in str(exc_info.value.detail)


class TestMakeChoiceEndpoint:
    """测试选择端点"""

    @pytest.mark.usefixtures("isolated_story_settings")
    @pytest.mark.parametrize("finished", [True, False])
    def test_choice_requires_an_open_event(self, client, finished):
        from config.settings import settings
        from src.api.deps import create_token
        from src.database.singletons import get_game_db
        from tests.story_commit_fixture import saved_story

        with saved_story(daily=False, current=False) as (game_id, user, loop, calls):
            if finished:
                loop.player_state.week = settings.TOTAL_WEEKS
                assert get_game_db().save_game_progress(game_id, loop.player_state)
            assert loop.is_game_over() is finished
            response = client.post(
                f"/games/{game_id}/choice", json={"option_index": 0},
                headers={"Authorization": f"Bearer {create_token(user)}"},
            )
            assert response.status_code == 400
            assert "No current event" in response.json()["detail"] and not calls

    @pytest.mark.usefixtures("isolated_story_settings")
    def test_choice_sync_cannot_assume_the_last_round_was_the_requested_choice(self, client):
        from src.api.deps import create_token
        from src.database.singletons import get_game_db
        from tests.story_commit_fixture import saved_story

        with saved_story(daily=False, current=False) as (game_id, user, loop, calls):
            loop.player_state.round_history = [
                {"week": 0, "round": 0, "story_continuation": "旧结果。", "choice": "出门。"}
            ]
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            response = client.post(
                f"/games/{game_id}/choice-sync", json={"option_index": 2},
                headers={"Authorization": f"Bearer {create_token(user)}"},
            )
            assert response.status_code == 409
            assert "旧结果" not in response.text and not calls

    @pytest.mark.usefixtures("isolated_story_settings")
    def test_choice_sync_does_not_return_processed_history_to_anonymous_user(self, client):
        from src.api.session_store import session_store
        from src.database.models import Game, SessionLocal
        from src.database.singletons import get_game_db
        from tests.story_commit_fixture import saved_story

        with saved_story(daily=False, current=False) as (game_id, user, loop, calls):
            loop.player_state.round_history = [{"story_continuation": "private saved result"}]
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            with SessionLocal.begin() as db:
                db.get(Game, game_id).user_id = None
            session_store.put(game_id, loop, user_id=None, language="zh")
            try:
                response = client.post(f"/games/{game_id}/choice-sync", json={"option_index": 0})
                assert response.status_code == 422
                assert "choice_already_processed" in str(response.json()["detail"])
                assert "private saved result" not in response.text and not calls
            finally:
                session_store.remove(game_id, None)


class TestCustomChoiceEndpoint:
    """测试自定义选择端点"""

    def test_custom_choice_endpoint_exists(self):
        """测试自定义选择端点存在"""
        from src.api.routers.gameplay.choices import router

        routes = [route.path for route in router.routes]
        assert any("custom-choice" in path for path in routes)


class TestChoiceRouterStructure:
    """测试路由结构"""

    def test_router_exists(self):
        """测试路由器存在"""
        assert router is not None

    def test_router_has_routes(self):
        """测试路由器有路由"""
        routes = [route.path for route in router.routes]
        assert any("choice" in path for path in routes)

    def test_custom_choice_endpoint_exists(self):
        """测试自定义选择端点存在"""
        routes = [route.path for route in router.routes]
        assert any("custom-choice" in path for path in routes)
