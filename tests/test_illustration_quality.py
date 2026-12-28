"""Compare, correct, then publish through real HTTP and local SQLite."""

import base64
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from src.ai.image_exceptions import ImageProviderError
from src.services.image import ImageProviderServiceError
from src.services.image.scene_prefetch import DailyScene, ScenePrefetch
from src.services.image_service import ImageService
from tests.test_h3_scene_references import STORY, photo, scene_args, scene_setup  # noqa: F401
from tests.test_minimax_image_generation_contract import _MiniMaxCaptureHandler

pytestmark = [pytest.mark.integration]


def decision(issues, *, model="MiniMax-M3.1-Flash", stop="end_turn"):
    return {
        "model": model, "stop_reason": stop, "content": [
            {"type": "thinking", "thinking": "not an answer"},
            {"type": "text", "text": json.dumps({
                "issues": issues, "verdict": "repair" if issues else "pass",
            })},
        ],
    }


def enable_review(monkeypatch, responses, *, model="MiniMax-M3.1-Flash"):
    monkeypatch.setenv("MINIMAX_IMAGE_REVIEW_ENABLED", "true")
    monkeypatch.setenv("MINIMAX_IMAGE_REVIEW_MODEL", model)
    pictures = iter([photo(171), photo(192)])
    decisions = iter(responses)

    def respond(handler):
        if handler.path == "/anthropic/v1/messages":
            return next(decisions)
        return {"data": [{"b64_json": base64.b64encode(next(pictures)).decode()}]}

    monkeypatch.setattr(_MiniMaxCaptureHandler, "image_response", property(respond))


def test_review_then_publish_only_corrected_picture(scene_setup, monkeypatch):
    db, storage, client, server = scene_setup
    enable_review(monkeypatch, [
        decision(["identity", "era", "missing_person"], model="MiniMax-M4"),
        decision([], model="MiniMax-M4"),
    ], model="MiniMax-M4")
    scene = ImageService(db, client, storage).generate_round_scene_image(**scene_args())
    assert [r["path"] for r in server.requests_seen] == [
        "/v1/images/edits", "/anthropic/v1/messages", "/v1/images/edits", "/anthropic/v1/messages",
    ]
    first, review, second, recheck = [r["body"] for r in server.requests_seen]
    assert first["images"] == second["images"]
    assert review["model"] == "MiniMax-M4"
    items = review["messages"][0]["content"]
    assert sum(i["type"] == "image" for i in items) == len(first["images"]) + 1
    assert items[-2]["source"]["data"] != recheck["messages"][0]["content"][-2]["source"]["data"]
    assert "周芸" in items[-1]["text"] and "图2" in items[-1]["text"]
    assert "纠正" in second["prompt"] and "时代" in second["prompt"] and "漏" in second["prompt"]
    assert scene.final_prompt in second["prompt"]
    assert Image.open(io.BytesIO(storage.get_image_data(scene.storage_path))).getpixel((0, 0))[0] == 192


@pytest.mark.parametrize("bad", [
    {"content": [{"type": "text", "text": "not JSON"}]},
    decision(["unknown; untrusted"]), decision(["identity"], stop="max_tokens"),
    {"base_resp": {"status_code": 1002}, "content": []},
    {**decision(["era"]), "base_resp": {"status_code": 1002}},
])
def test_unavailable_reviewer_does_not_regenerate_or_claim_success(
    scene_setup, monkeypatch, caplog, bad,
):
    caplog.set_level(logging.INFO, logger="diagnostic")
    db, storage, client, server = scene_setup
    enable_review(monkeypatch, [bad])
    scene = ImageService(db, client, storage).generate_round_scene_image(**scene_args())
    assert len(server.requests_seen) == 2
    assert Image.open(io.BytesIO(storage.get_image_data(scene.storage_path))).getpixel((0, 0))[0] == 171
    reports = [r.event_data for r in caplog.records if r.msg == "illustration_review"]
    assert [r["outcome"] for r in reports] == ["unchecked"]
    assert "沈安" not in str(reports) and "base64" not in str(reports)


def test_double_failure_keeps_previous_art_and_has_finite_cost(scene_setup, monkeypatch):
    db, storage, client, server = scene_setup
    service = ImageService(db, client, storage)
    current = service.generate_round_scene_image(**scene_args())
    path = current.storage_path
    enable_review(monkeypatch, [decision(["identity"]), decision(["identity"])])
    with pytest.raises(ImageProviderServiceError) as exc:
        service.regenerate_round_scene_image(
            game_id=1, round_number=5, story_text=STORY, character_settings={},
            player_name="沈安", user_prompt="放大一点", current_scene_id=current.scene_id,
        )
    assert exc.value.code == "image_quality_rejected"
    assert "变脸" in exc.value.public_message
    assert len(server.requests_seen) == 5
    assert current.storage_path == path and Image.open(io.BytesIO(storage.get_image_data(path))).getpixel((0, 0))[0] == 200


def test_failed_prefetch_cannot_charge_another_two_renders_when_consumed(scene_setup, monkeypatch):
    db, storage, client, server = scene_setup
    enable_review(monkeypatch, [decision(["wardrobe"]), decision(["era"])])
    daily = DailyScene(1, 5, "2025-09-06", STORY, {}, "沈安")
    prepared = ImageService(db, client, storage).prepare_daily_scene(daily)
    cache = ScenePrefetch()
    with ThreadPoolExecutor(max_workers=1) as executor:
        cache.submit(daily, executor, lambda: prepared)
    with pytest.raises(ImageProviderError) as exc:
        cache.take(daily, lambda: 2, lambda snapshot: snapshot.matches(db))
    assert exc.value.code == "image_quality_rejected"
    assert len(server.requests_seen) == 4
