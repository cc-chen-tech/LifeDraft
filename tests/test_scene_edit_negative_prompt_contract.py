"""Scene edit negative prompt contract tests.

验证 scene_service 的 edit_image 调用传入场景专用的 negative_prompt。
Layer 3: 契约测试。
"""

import pytest

pytestmark = [pytest.mark.unit]


class TestSceneEditNegativePrompt:
    """测试场景编辑使用专用 negative_prompt"""

    def test_scene_edit_negative_prompt_is_stronger_than_default(self):
        """SCENE_EDIT_NEGATIVE_PROMPT 应比 DEFAULT_EDIT_NEGATIVE_PROMPT 包含更多场景约束"""
        from src.ai.image_config import DEFAULT_EDIT_NEGATIVE_PROMPT
        from src.services.image.scene_service import SceneImageService

        scene_negative = SceneImageService.SCENE_EDIT_NEGATIVE_PROMPT

        assert (
            DEFAULT_EDIT_NEGATIVE_PROMPT in scene_negative
        ), "场景 negative_prompt 应基于默认 negative_prompt"
        assert "半身像" in scene_negative, "应包含场景约束：半身像"
        assert "特写" in scene_negative, "应包含场景约束：特写"
        assert "裁剪" in scene_negative, "应包含场景约束：裁剪"
        assert "多人重叠" in scene_negative, "应包含场景约束：多人重叠"
        assert "人物缺失" in scene_negative, "应包含场景约束：人物缺失"
        assert "遗漏人物" in scene_negative, "应包含场景约束：遗漏人物"
        assert len(scene_negative) > len(
            DEFAULT_EDIT_NEGATIVE_PROMPT
        ), "场景 negative_prompt 应比默认更长"

    def test_generate_round_scene_image_passes_scene_negative_prompt(
        self, db_session, tmp_path, monkeypatch
    ):
        """Verify the reference and scene constraints at the provider HTTP boundary."""
        from config.settings import settings
        from src.ai.image_client import ImageClient
        from src.database.models import Game, Image
        from src.services.image_service import ImageService
        from src.services.image_storage import ImageStorageService
        from tests.test_local_minimax_provider_contracts import PNG_BYTES, MiniMaxLoopbackServer

        monkeypatch.setenv("MINIMAX_E2E_LOCAL_IMAGE", "false")
        monkeypatch.setattr(settings, "SCENE_ANALYZER_API_KEY", None)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
        storage = ImageStorageService(storage_type="local", local_path=tmp_path)
        storage.get_full_path("1/character/reference.png").parent.mkdir(parents=True)
        storage.get_full_path("1/character/reference.png").write_bytes(PNG_BYTES)
        db_session.add(Game(game_id=1, initial_state={}))
        portrait = Image(
            game_id=1,
            image_type="character",
            entity_key="player_main",
            entity_name="测试玩家",
            prompt_text="",
            storage_path="1/character/reference.png",
            storage_type="local",
        )
        db_session.add(portrait)
        db_session.commit()
        with MiniMaxLoopbackServer() as server:
            client = ImageClient(api_key="local-only", base_url=server.base_url, model="image-01")
            service = ImageService(db_session, image_client=client, storage_service=storage)
            scene = service.generate_round_scene_image(
                game_id=1,
                round_number=1,
                story_text="测试玩家在现代会议室发言。",
                character_settings={},
                player_name="测试玩家",
                player_image_id=portrait.image_id,
                week=0,
            )
            assert scene.referenced_images == [portrait.image_id]
            assert len(server.requests_seen) == 1
            request = server.requests_seen[0]["body"]
            assert request["subject_reference"][0]["type"] == "character"
            _, separator, negative = request["prompt"].partition("\nAvoid: ")
            assert separator
            assert "赛博朋克" in negative and "多人重叠" in negative
