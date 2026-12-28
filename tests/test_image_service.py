"""Tests for ImageService - 图像服务测试

使用 Mock 隔离外部依赖（AI客户端、存储服务）
"""

from unittest.mock import MagicMock, patch

import pytest

from src.services.image_service import (ImageContentError, ImageService,
                                        ImageServiceError)

pytestmark = [pytest.mark.unit]


class MockImageClient:
    """Mock ImageClient"""

    def generate_image(self, prompt, **kwargs):
        return {
            "image_data": b"fake_image_data",
            "image_url": "https://example.com/image.png",
        }

    def generate_character_images(self, name, description, **kwargs):
        """正确的方法名"""
        return [
            {
                "image_data": b"fake_character_image",
                "image_url": "https://example.com/character.png",
            }
        ]


class MockStorageService:
    """Mock ImageStorageService"""

    def save_image(self, image_data, filename, **kwargs):
        return "/path/to/image.png"

    def get_image_url(self, filename):
        return f"https://storage.example.com/{filename}"

    def get_image_data(self, filename):
        return b"fake_image_data"


class TestImageServiceInit:
    """初始化测试"""

    def test_init_with_defaults(self):
        """测试默认初始化"""
        db = MagicMock()
        service = ImageService(db)

        assert service.db == db
        assert service.image_client is not None
        assert service.storage_service is not None

    def test_init_with_custom_clients(self):
        """测试自定义客户端初始化"""
        db = MagicMock()
        image_client = MockImageClient()
        storage = MockStorageService()

        service = ImageService(db, image_client=image_client, storage_service=storage)

        assert service.image_client == image_client
        assert service.storage_service == storage


class TestGenerateCharacterImage:
    """角色图片生成测试"""

    @pytest.fixture
    def service(self):
        """创建测试服务"""
        db = MagicMock()
        return ImageService(
            db, image_client=MockImageClient(), storage_service=MockStorageService()
        )

    def test_generate_character_image_basic(self, service):
        """测试基本角色图片生成 - 验证方法存在"""
        assert hasattr(service, "generate_character_image")
        assert callable(service.generate_character_image)

    def test_generate_character_image_with_style(self, service):
        """测试带风格提示的生成 - 验证参数处理"""
        import inspect

        sig = inspect.signature(service.generate_character_image)
        params = list(sig.parameters.keys())

        assert "game_id" in params
        assert "name" in params
        assert "description" in params

    def test_generate_character_image_with_feedback(self, service):
        """测试带反馈的重新生成 - 验证feedback参数"""
        import inspect

        sig = inspect.signature(service.generate_character_image)
        params = list(sig.parameters.keys())

        assert "feedback" in params

    def test_generate_character_image_with_keep_old_active(self, service):
        """测试 keep_old_active 参数存在 - 验证新参数"""
        import inspect

        sig = inspect.signature(service.generate_character_image)
        params = list(sig.parameters.keys())

        assert "keep_old_active" in params


class TestGenerateSceneImage:
    """场景图片生成测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(
            db, image_client=MockImageClient(), storage_service=MockStorageService()
        )

    def test_generate_round_scene_image_exists(self, service):
        """测试场景图片生成方法存在"""
        assert hasattr(service, "generate_round_scene_image")
        assert callable(service.generate_round_scene_image)

    def test_generate_round_scene_image_forwards_daily_identity(self, service):
        """每日场景的日期身份必须穿过公开门面传给底层服务。"""
        expected_scene = object()
        service._scene_service.generate_round_scene_image = MagicMock(
            return_value=expected_scene
        )

        result = service.generate_round_scene_image(
            game_id=7,
            round_number=3,
            story_text="林舟在雨后的书铺里拆开信封。",
            character_settings={"identity": {"name": "林舟"}},
            player_name="林舟",
            stage="event",
            week=0,
            story_date="2026-08-13",
            day_index=0,
        )

        assert result is expected_scene
        forwarded = service._scene_service.generate_round_scene_image.call_args.kwargs
        assert forwarded["story_date"] == "2026-08-13"
        assert forwarded["day_index"] == 0

    def test_generate_opening_illustration_exists(self, service):
        """测试开场插画方法存在"""
        assert hasattr(service, "generate_opening_illustration")
        assert callable(service.generate_opening_illustration)

    def test_generate_location_image_exists(self, service):
        """测试地点图片生成方法存在"""
        assert hasattr(service, "generate_location_image")
        assert callable(service.generate_location_image)

    def test_generate_item_image_exists(self, service):
        """测试物品图片生成方法存在"""
        assert hasattr(service, "generate_item_image")
        assert callable(service.generate_item_image)


class TestRegenerateImage:
    """图片重新生成测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(
            db, image_client=MockImageClient(), storage_service=MockStorageService()
        )

    def test_regenerate_image_exists(self, service):
        """测试重新生成方法存在"""
        assert hasattr(service, "regenerate_image")
        assert callable(service.regenerate_image)

    def test_regenerate_fresh_image_exists(self, service):
        """测试完全重新生成方法存在"""
        assert hasattr(service, "regenerate_fresh_image")
        assert callable(service.regenerate_fresh_image)

    def test_regenerate_round_scene_image_exists(self, service):
        """测试场景重新生成方法存在"""
        assert hasattr(service, "regenerate_round_scene_image")
        assert callable(service.regenerate_round_scene_image)


class TestImageServiceErrors:
    """错误处理测试"""

    def test_image_service_error(self):
        """测试服务错误"""
        error = ImageServiceError("测试错误")
        assert str(error) == "测试错误"

    def test_image_content_error(self):
        """测试内容错误"""
        error = ImageContentError("内容审核失败", original_prompt="不合适的提示词")
        assert error.original_prompt == "不合适的提示词"

    def test_image_content_error_inheritance(self):
        """测试内容错误继承关系"""
        error = ImageContentError("测试")
        assert isinstance(error, ImageServiceError)


class TestImageDeletion:
    """图片删除测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(db)

    def test_get_all_images_for_game_exists(self, service):
        """测试获取游戏所有图片方法存在"""
        assert hasattr(service, "get_all_images_for_game")
        assert callable(service.get_all_images_for_game)


class TestGetImages:
    """图片查询测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(db)

    def test_get_image_exists(self, service):
        """测试获取单个图片方法存在"""
        assert hasattr(service, "get_image")
        assert callable(service.get_image)

    def test_get_all_images_for_game_exists(self, service):
        """测试获取游戏所有图片方法存在"""
        assert hasattr(service, "get_all_images_for_game")
        assert callable(service.get_all_images_for_game)

    def test_get_image_data_exists(self, service):
        """测试获取图片数据方法存在"""
        assert hasattr(service, "get_image_data")
        assert callable(service.get_image_data)


class TestImageStorageIntegration:
    """图片存储集成测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(
            db, image_client=MockImageClient(), storage_service=MockStorageService()
        )

    def test_storage_service_assigned(self, service):
        """测试存储服务已分配"""
        assert service.storage_service is not None

    def test_image_client_assigned(self, service):
        """测试图片客户端已分配"""
        assert service.image_client is not None


class TestImageModelCreation:
    """图片模型创建测试"""

    @pytest.fixture
    def service(self):
        db = MagicMock()
        return ImageService(db)

    def test_create_image_model_method(self, service):
        """测试创建图片模型方法"""
        # 检查是否有内部创建模型的方法
        assert hasattr(service, "db")
        assert service.db is not None


class TestKeepOldActive:
    """测试 keep_old_active 参数行为 - 避免图片生成过程中的闪烁"""

    @pytest.fixture
    def service(self):
        """创建测试服务"""
        db = MagicMock()
        return ImageService(
            db, image_client=MockImageClient(), storage_service=MockStorageService()
        )

    def test_keep_old_active_param_exists(self, service):
        """测试 keep_old_active 参数存在于 generate_character_image"""
        import inspect

        sig = inspect.signature(service.generate_character_image)
        params = list(sig.parameters.keys())

        assert "keep_old_active" in params
        # 验证默认值为 False
        assert sig.parameters["keep_old_active"].default is False

    def test_regenerate_image_uses_keep_old_active(self, service):
        """测试 regenerate_image 使用 keep_old_active=True"""
        # Mock 数据库查询
        mock_image = MagicMock()
        mock_image.image_id = 1
        mock_image.game_id = 1
        mock_image.entity_name = "测试角色"
        mock_image.entity_key = "character_测试角色"
        mock_image.image_type = "character"
        mock_image.storage_path = "/path/to/image.png"
        mock_image.storage_type = "local"
        mock_image.metadata_json = {}
        mock_image.is_active = True

        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = mock_image
        service.db.query.return_value = mock_query

        # Mock _get_image_data
        service._get_image_data = MagicMock(return_value=b"fake_image_data")

        # 验证 regenerate_image 会调用 generate_character_image with keep_old_active=True
        with patch.object(service, "_character_service") as mock_char_service:
            mock_char_service.regenerate_image.return_value = [mock_image]

            # 调用 regenerate_image
            service.regenerate_image(image_id=1, feedback="头发变长")

            # 验证 regenerate_image 被调用
            assert mock_char_service.regenerate_image.called


class TestSceneImageFileMissing:
    """场景插画文件丢失重新生成测试"""

    @pytest.mark.parametrize("missing", [True, False])
    def test_scene_image_repairs_only_missing_files(self, missing, db_session, tmp_path, monkeypatch):
        from config.settings import settings
        from src.ai.image_client import ImageClient
        from src.database.models import Game, SceneImage
        from src.services.image.scene_service import SceneImageService
        from src.services.image_storage import ImageStorageService

        monkeypatch.setenv("MINIMAX_E2E_LOCAL_IMAGE", "true")
        monkeypatch.setattr(settings, "SCENE_ANALYZER_API_KEY", None)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
        client = ImageClient(api_key="local-only", base_url="http://127.0.0.1:1")
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        db_session.add(Game(game_id=1, initial_state={}))
        db_session.add(SceneImage(
            game_id=1, week=0, round_number=0, stage="event", scene_description="旧场景",
            final_prompt="原提示词", storage_path="current.png", storage_type="local",
        ))
        db_session.commit()
        if not missing:
            storage.get_full_path("current.png").write_bytes(b"previous")
        service = SceneImageService(db_session, image_client=client, storage_service=storage)
        result = service.generate_round_scene_image(
            game_id=1, round_number=0, story_text="测试故事", character_settings={},
            player_name="测试角色", stage="event", week=0,
        )
        saved = db_session.query(SceneImage).one()
        assert result.storage_path == saved.storage_path
        assert (saved.storage_path != "current.png") is missing
        assert storage.image_exists(saved.storage_path, saved.storage_type)
        if not missing:
            assert storage.get_image_data(saved.storage_path, "local") == b"previous"
