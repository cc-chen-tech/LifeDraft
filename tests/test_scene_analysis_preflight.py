"""Exercise the real scene SDK and image provider over isolated HTTP sockets."""

import logging
from dataclasses import asdict

import pytest

from config.settings import Settings, settings
from src.ai.image_client import ImageClient
from src.ai.image_exceptions import ImageProviderError
from src.ai.image_generator import _image_cache
from src.api.routers.gameplay.sse_helpers import (
    RoundIllustrationJob,
    _generate_round_illustration,
)
from src.database.models import Game, SceneImage, SessionLocal
from src.game.round.illustration_service import RoundIllustrationService
from src.services.image.scene_service import SceneImageService
from src.services.image_storage import ImageStorageService
from tests.test_local_minimax_provider_contracts import MiniMaxLoopbackServer
from tests.test_minimax_image_generation_contract import MiniMaxCaptureServer

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("story_edit_db")]

QUOTE = "他伸手托住纸鸢的竹架。"
STORY = "旧城南门边，雨声将歇。" + QUOTE
JOB = RoundIllustrationJob(1, 0, 1, "event", STORY, {}, "于谦", {}, [])


@pytest.fixture
def providers(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="src.ai.image_client")
    # A valid response makes an accidental extra text call observable even when it succeeds.
    message = {"role": "assistant", "content": "【场景描述】" + QUOTE}
    completion = {
        "id": "scene",
        "model": "deepseek-v4-flash",
        "created": 1,
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }
    with MiniMaxCaptureServer(completion) as text, MiniMaxLoopbackServer() as images:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("MINIMAX_IMAGE_REVIEW_ENABLED", "true")
        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
        monkeypatch.delenv("MINIMAX_E2E_LOCAL_IMAGE", raising=False)
        monkeypatch.setattr(Settings, "IMAGE_API_KEY", None)
        monkeypatch.setattr(Settings, "IMAGE_API_BASE_URL", images.base_url)
        monkeypatch.setattr(Settings, "OPENAI_BASE_URL", None)
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-text")
        monkeypatch.setattr(settings, "SCENE_ANALYZER_API_KEY", None)
        monkeypatch.setattr(settings, "SCENE_ANALYZER_BASE_URL", text.base_url + "/v1")
        monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
        monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
        monkeypatch.setattr(settings, "AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES", False)
        with SessionLocal() as db:
            db.add(
                Game(
                    game_id=1,
                    initial_state={
                        "week": 0,
                        "current_round": 1,
                        "current_event_data": {"event_description": STORY},
                    },
                )
            )
            db.commit()
        _image_cache.clear()
        try:
            yield text.requests_seen, images.requests_seen
        finally:
            _image_cache.clear()


def draw(db):
    service = RoundIllustrationService(ImageClient(), ImageStorageService(), db)
    service.generate_round_illustration(**asdict(JOB), existing_images=[])


@pytest.mark.parametrize("entry", ["weekly", "no-url", "opening", "daily"])
def test_missing_provider_skips_paid_analysis_but_retains_configuration_error(
    providers, entry, monkeypatch, caplog
):
    text, images = providers
    if entry == "no-url":
        monkeypatch.setattr(Settings, "IMAGE_API_KEY", "local-image")
        monkeypatch.setattr(Settings, "IMAGE_API_BASE_URL", None)
    with SessionLocal() as db:
        with pytest.raises(ImageProviderError) as raised:
            if entry == "opening":
                ImageClient().generate_opening_illustration(STORY, {})
            elif entry == "daily":
                SceneImageService(db).render_round_scene(
                    game_id=1,
                    story_text=STORY,
                    character_settings={},
                    player_name="于谦",
                    player_image_id=None,
                    week=0,
                    get_player_image_func=None,
                    speculative=True,
                )
            else:
                draw(db)
        assert raised.value.category == "configuration"
        assert raised.value.code == "image_provider_not_configured"
        assert not raised.value.retryable
        assert db.query(SceneImage).count() == 0
    assert not text and not images
    assert QUOTE not in caplog.text


@pytest.mark.parametrize("local", [False, True])
def test_configured_and_local_images_keep_the_selected_quote_then_reuse_saved_art(
    providers, monkeypatch, local, caplog
):
    text, images = providers
    if local:
        monkeypatch.setenv("MINIMAX_E2E_LOCAL_IMAGE", "1")
    else:
        monkeypatch.setenv("MINIMAX_API_KEY", "local-image")
    with SessionLocal() as db:
        draw(db)
        scene = db.query(SceneImage).one()
        assert scene.scene_description == QUOTE
        assert ImageStorageService().get_image_data(scene.storage_path, scene.storage_type)
        assert [item["path"] for item in text] == ["/v1/chat/completions"]
        assert STORY in text[0]["body"]["messages"][-1]["content"]
        expected = [] if local else ["/v1/images/generations", "/anthropic/v1/messages"]
        assert [item["path"] for item in images] == expected
        if not local:
            assert QUOTE in images[0]["body"]["prompt"]
        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
        monkeypatch.delenv("MINIMAX_E2E_LOCAL_IMAGE", raising=False)
        caplog.clear()
        _generate_round_illustration(JOB)
        assert not any(record.levelno >= logging.ERROR for record in caplog.records)
        assert db.query(SceneImage).one().scene_id == scene.scene_id
        assert len(text) == 1 and [item["path"] for item in images] == expected


def test_unconfigured_renderer_can_still_reuse_a_cached_local_prompt(
    providers, monkeypatch, caplog
):
    text, images = providers
    with SessionLocal() as db:
        with monkeypatch.context() as env:
            env.setenv("MINIMAX_API_KEY", "local-image")
            env.setattr(settings, "OPENAI_API_KEY", None)
            draw(db)
        original = db.query(SceneImage).one()
        assert original.scene_description == STORY
        prompt = original.final_prompt
        db.delete(original)
        db.commit()
        caplog.clear()
        draw(db)
        cached = db.query(SceneImage).one()
        assert cached.final_prompt == prompt
        assert ImageStorageService().get_image_data(cached.storage_path, cached.storage_type)
    assert not text and [item["path"] for item in images] == ["/v1/images/generations", "/anthropic/v1/messages"]
    assert QUOTE not in caplog.text
