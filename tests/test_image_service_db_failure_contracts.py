"""Real-DB contracts for deterministic scene image delivery and failure rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.ai.image_exceptions import ImageProviderError
from src.database.models import Game, SceneImage
from src.services.image import ImageProviderServiceError
from src.services.image.scene_service import SceneImageService
from src.services.image_storage import ImageStorageService


class _SceneProvider:
    def analyze_story_for_illustration(self, *, story_text, character_info):
        assert story_text
        assert character_info["name"] == "林见微"
        return "雨夜的产品发布会现场", "cinematic rainy product launch"

    def generate_image(self, *, prompt, size, extra_params):
        assert "cinematic" in prompt
        assert size == "1664*928"
        assert extra_params == {"prompt_extend": True}
        return b"local-scene-image", prompt


class _CapacityProvider(_SceneProvider):
    def generate_image(self, **_kwargs):
        raise ImageProviderError(
            code="minimax_2056",
            category="capacity",
            retryable=False,
            public_message="图片生成额度暂时不可用，请稍后再试",
        )


def _game(db_session) -> Game:
    game = Game(language="zh", initial_state={"week": 4})
    db_session.add(game)
    db_session.commit()
    return game


@pytest.mark.integration
def test_scene_provider_fake_persists_readable_local_delivery(db_session, tmp_path: Path) -> None:
    game = _game(db_session)
    storage = ImageStorageService(local_path=tmp_path)
    service = SceneImageService(db_session, image_client=_SceneProvider(), storage_service=storage)

    scene = service.generate_round_scene_image(
        game_id=game.game_id,
        round_number=2,
        story_text="林见微在雨夜发布会上发现了数据异常。",
        character_settings={"era": {"era_description": "现代都市"}},
        player_name="林见微",
        week=4,
        stage="event",
    )

    persisted = db_session.query(SceneImage).filter(SceneImage.scene_id == scene.scene_id).one()
    assert persisted.game_id == game.game_id
    assert (persisted.week, persisted.round_number, persisted.stage) == (4, 2, "event")
    assert persisted.scene_description == "雨夜的产品发布会现场"
    assert "cinematic rainy product launch" in persisted.final_prompt
    assert "雨夜的产品发布会现场" in persisted.final_prompt
    assert persisted.storage_type == "local"
    assert storage.get_full_path(str(persisted.storage_path)).read_bytes() == b"local-scene-image"


@pytest.mark.integration
def test_provider_failure_rolls_back_scene_slot_and_preserves_safe_metadata(db_session, tmp_path: Path) -> None:
    game = _game(db_session)
    service = SceneImageService(
        db_session,
        image_client=_CapacityProvider(),
        storage_service=ImageStorageService(local_path=tmp_path),
    )

    with pytest.raises(ImageProviderServiceError) as raised:
        service.generate_round_scene_image(
            game_id=game.game_id,
            round_number=3,
            story_text="林见微等待供应商恢复。",
            character_settings={},
            player_name="林见微",
            week=4,
            stage="result",
        )

    assert raised.value.code == "minimax_2056"
    assert raised.value.category == "capacity"
    assert raised.value.retryable is False
    assert (
        db_session.query(SceneImage)
        .filter(
            SceneImage.game_id == game.game_id,
            SceneImage.week == 4,
            SceneImage.round_number == 3,
            SceneImage.stage == "result",
        )
        .count()
        == 0
    )


@pytest.mark.integration
@pytest.mark.parametrize("reject_again", [False, True])
def test_reference_scene_rewrites_rejected_input_once(db_session, tmp_path, reject_again):
    from unittest.mock import Mock
    from src.ai.image_exceptions import ContentInspectionError

    provider = Mock(spec=["analyze_story_for_illustration", "edit_image", "rewrite_prompt_for_content_safety"])
    provider.analyze_story_for_illustration.return_value = ("原场景", "原画面")
    rejection = ContentInspectionError("审核未通过")
    provider.edit_image.side_effect = [
        rejection, rejection if reject_again else [(b"image", "公园的长椅")],
    ]
    provider.rewrite_prompt_for_content_safety.return_value = ("公园", "公园的长椅")
    service = SceneImageService(db_session, image_client=provider, storage_service=ImageStorageService(local_path=tmp_path))
    game = _game(db_session)
    kwargs = dict(game_id=game.game_id, week=0, round_number=1, story_text="故事",
                  character_settings={}, player_name="主角", get_player_image_func=lambda *_: ("ref", None))

    if reject_again:
        with pytest.raises(ImageProviderServiceError) as raised:
            service.generate_round_scene_image(**kwargs)
        assert raised.value.code == "image_content_rejected"
        assert raised.value.retryable is False
        assert "场景描述" in raised.value.public_message and "参考图" in raised.value.public_message
        assert db_session.query(SceneImage).filter_by(game_id=game.game_id).count() == 0
    else:
        scene = service.generate_round_scene_image(**kwargs)
        assert scene.scene_description == "公园"
        assert scene.final_prompt == "公园的长椅"

    first, second = provider.edit_image.call_args_list
    provider.rewrite_prompt_for_content_safety.assert_called_once()
    assert provider.rewrite_prompt_for_content_safety.call_args.kwargs["original_prompt"] == first.kwargs["prompt"]
    assert second.kwargs["prompt"] == "公园的长椅"
    assert second.kwargs["reference_image"] == first.kwargs["reference_image"]


@pytest.mark.integration
def test_text_scene_does_not_resubmit_an_unchanged_rewrite(db_session, tmp_path):
    from unittest.mock import Mock
    from src.ai.image_exceptions import ContentInspectionError

    provider = Mock(spec=_SceneProvider)
    provider.analyze_story_for_illustration.return_value = ("原场景", "原画面")
    provider.generate_image.side_effect = ContentInspectionError("审核未通过")
    provider.rewrite_prompt_for_content_safety = Mock(
        side_effect=lambda **kwargs: ("原场景", kwargs["original_prompt"]),
    )
    service = SceneImageService(db_session, image_client=provider, storage_service=ImageStorageService(local_path=tmp_path))
    with pytest.raises(ImageProviderServiceError) as raised:
        service.generate_round_scene_image(
            game_id=_game(db_session).game_id, week=0, round_number=1, story_text="故事",
            character_settings={}, player_name="主角",
        )
    assert raised.value.code == "image_content_rejected"
    provider.generate_image.assert_called_once()
    provider.rewrite_prompt_for_content_safety.assert_called_once()
