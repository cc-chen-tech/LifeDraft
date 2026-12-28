from __future__ import annotations

from uuid import uuid4
from time import monotonic, sleep

from fastapi.testclient import TestClient

from src.api.deps import get_current_user
from src.api.main import app
from src.database.models import SessionLocal, User, init_db
from src.services.story_voice_reading import normalize_text_hash
import pytest

pytestmark = [pytest.mark.unit]


def _create_user() -> int:
    init_db()
    session = SessionLocal()
    try:
        user = User(
            private_id=f"route-{uuid4().hex[:20]}",
            public_id=f"R{uuid4().hex[:7]}",
            display_name="Route listener",
        )
        session.add(user)
        session.commit()
        return int(user.user_id)
    finally:
        session.close()


def test_read_route_queues_background_paragraph_generation(monkeypatch) -> None:
    monkeypatch.setenv("MINIMAX_E2E_LOCAL_AUDIO", "true")
    user_id = _create_user()
    text = "路由第一段。\n\n路由第二段。"
    app.dependency_overrides[get_current_user] = lambda: user_id
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/voice-reading/read",
                json={
                    "context": {
                        "source_type": "current_story",
                        "game_id": 990,
                        "week": 1,
                        "round_number": 1,
                        "stage": "event",
                        "day_index": 0,
                        "story_date": "2026-08-15",
                        "text_hash": normalize_text_hash(text),
                        "text": text,
                    },
                    "voice_id": "warm_female",
                    "speed": 1.0,
                },
            )

            assert response.status_code == 200
            queued = response.json()
            assert queued["status"] == "queued"
            assert len(queued["segments"]) == 2

            deadline = monotonic() + 5
            while True:
                recovered = client.get(f"/api/voice-reading/jobs/{queued['job_id']}")
                if recovered.json()["status"] in {"ready", "failed"} or monotonic() >= deadline:
                    break
                sleep(0.01)
            assert recovered.status_code == 200
            assert recovered.json()["status"] == "ready"
            assert all(segment["audio_url"] for segment in recovered.json()["segments"])
    finally:
        app.dependency_overrides.clear()


def test_progress_routes_round_trip_only_for_current_user(monkeypatch) -> None:
    monkeypatch.setenv("MINIMAX_E2E_LOCAL_AUDIO", "true")
    user_id = _create_user()
    app.dependency_overrides[get_current_user] = lambda: user_id
    payload = {
        "game_id": 990,
        "day_index": 4,
        "story_date": "2026-08-15",
        "text_hash": "route-progress-hash",
        "voice_id": "calm_male",
        "speed": 1.25,
        "paragraph_index": 3,
        "position_ms": 2180,
        "completed": False,
    }
    try:
        with TestClient(app) as client:
            saved = client.patch("/api/voice-reading/progress", json=payload)
            loaded = client.get(
                "/api/voice-reading/progress",
                params={key: payload[key] for key in (
                    "game_id", "day_index", "text_hash", "voice_id", "speed"
                )},
            )

            assert saved.status_code == 200
            assert loaded.status_code == 200
            assert loaded.json()["paragraph_index"] == 3
            assert loaded.json()["position_ms"] == 2180
    finally:
        app.dependency_overrides.clear()


def test_voice_preview_route_returns_cached_audio_contract(monkeypatch) -> None:
    user_id = _create_user()
    app.dependency_overrides[get_current_user] = lambda: user_id

    def fake_preview(self, voice_id: str):
        assert voice_id == "female-shaonv"
        return {
            "voice_id": voice_id,
            "audio_url": "/api/voice-reading/audio/preview-female-shaonv.mp3",
            "media_type": "audio/mpeg",
            "duration_ms": 1800,
        }

    monkeypatch.setattr(
        "src.services.story_voice_reading.StoryVoiceReadingService.preview_voice",
        fake_preview,
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/voice-reading/preview",
                json={"voice_id": "female-shaonv"},
            )

        assert response.status_code == 200
        assert response.json() == {
            "voice_id": "female-shaonv",
            "audio_url": "/api/voice-reading/audio/preview-female-shaonv.mp3",
            "media_type": "audio/mpeg",
            "duration_ms": 1800,
        }
    finally:
        app.dependency_overrides.clear()


def test_health_exposes_daily_tts_and_music_runtime_capabilities(monkeypatch) -> None:
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
    monkeypatch.setenv("ENABLE_DAILY_WORLD_PROJECTION_V1", "true")
    monkeypatch.setenv("MINIMAX_E2E_LOCAL_AUDIO", "true")

    with TestClient(app) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json()["capabilities"] == {
        "daily_timeline_v2": True,
        "daily_world_projection_v1": True,
        "daily_recommended_prefetch": False,
        "daily_recommended_tts_prefetch": False,
        "tts_provider": "minimax",
        "tts_provider_available": True,
        "tts_audio_transport": "range_v2",
        "music_runtime_enabled": False,
    }


def test_music_runtime_routes_are_not_registered() -> None:
    paths = {getattr(route, "path", "") for route in app.routes}

    assert not any(path == "/api/music" or path.startswith("/api/music/") for path in paths)


def test_cast_routes_queue_replay_preview_and_isolate_audio(monkeypatch) -> None:
    from src.database.models import Game
    from src.services.story_cast import LABELS

    monkeypatch.setenv("MINIMAX_E2E_LOCAL_AUDIO", "true")
    monkeypatch.setenv("STORY_TTS_DISABLE_NARRATION_PLAN_AI", "1")
    owner, visitor = _create_user(), _create_user()
    with SessionLocal() as session:
        game = Game(
            user_id=owner,
            initial_state={
                "age": 24,
                "player_name": "林远",
                "characters": {"陈建国": {"age": 46, "gender": "男", "role": "父亲"}},
            },
        )
        session.add(game)
        session.commit()
        gid = game.game_id
    text = "陈建国问：“明天出发吗？”你说：“好。”"
    context = dict(
        game_id=gid,
        source_type="current_story",
        week=1,
        round_number=0,
        stage="event",
        day_index=0,
        text=text,
        text_hash=normalize_text_hash(text),
    )
    payload = dict(context=context, voice_id=LABELS["新闻女声"], cast_revision=1)
    base = "/api/voice-reading"
    cast_url = f"{base}/cast/{gid}"
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: owner)
    with TestClient(app) as client:
        assert client.patch(cast_url, json={"revision": 0, "enabled": True}).status_code == 200
        queued = client.post(f"{base}/read", json=payload)
        assert queued.status_code == 200, queued.text
        deadline = monotonic() + 8
        while True:
            job = client.get(f"{base}/jobs/{queued.json()['job_id']}").json()
            if job["status"] in {"ready", "failed"} or monotonic() >= deadline:
                break
            sleep(0.02)
        assert job["status"] == "ready", job
        assert client.get(job["audio_url"], headers={"Range": "bytes=0-15"}).status_code == 206
        cast = client.get(cast_url).json()
        actor = next(a for a in cast["actors"] if a["name"] == "陈建国")
        assert actor["sample"] == "“明天出发吗？”"
        candidate = {"actor_id": actor["id"], "voice_id": LABELS["温润男声"]}
        preview = client.post(f"{base}/preview", json={**candidate, "game_id": gid})
        assert preview.status_code == 200, preview.text
        url = preview.json()["audio_url"]
        assert client.get(url).status_code == 200
        assert client.patch(cast_url, json={**candidate, "revision": 1}).status_code == 200
        assert client.post(f"{base}/read", json=payload).status_code == 409
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: visitor)
        assert client.get(cast_url).status_code == 404
        assert client.get(job["audio_url"]).status_code == 404
        assert client.get(url).status_code == 404


def test_speech_control_routes_persist_per_user_and_preview_without_saving(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MINIMAX_E2E_LOCAL_AUDIO", "true")
    monkeypatch.setenv("STORY_TTS_ASSET_DIR", str(tmp_path))
    owner, other = _create_user(), _create_user()
    settings = "/api/voice-reading/settings"
    preview = "/api/voice-reading/preview"
    rules = {
        "pronunciations": [{"word": "单明", "pinyin": "shan4 ming2"}],
        "mix_voice_id": "female-chengshu", "mix_percent": 35,
        "pauses": [{"after": "单明", "ms": 420}],
    }
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        with TestClient(app) as client:
            defaults = client.get(settings).json()["speech_controls"]
            assert defaults == {"pronunciations": [], "mix_voice_id": None, "mix_percent": 30, "pauses": []}
            draft = {"voice_id": "female-shaonv", "speech_controls": rules}
            first = client.post(preview, json=draft)
            assert first.status_code == 200
            url = first.json()["audio_url"]
            assert client.get(url).status_code == 200
            assert client.post(preview, json=draft).json()["audio_url"] == url
            assert client.get(settings).json()["speech_controls"] == defaults
            assert client.patch(settings, json={"speech_controls": rules}).json()["speech_controls"] == rules
            assert client.patch(settings, json={"selected_speed": 1.25}).json()["speech_controls"] == rules
            assert client.patch(settings, json={"speech_controls": {"mix_percent": 100}}).status_code == 422
            assert client.post(preview, json={**draft, "speech_controls": {"mix_voice_id": "bogus"}}).status_code == 422
            assert client.get(settings).json()["speech_controls"] == rules
            app.dependency_overrides[get_current_user] = lambda: other
            assert client.get(settings).json()["speech_controls"] == defaults
            assert client.get(url).status_code in (403, 404)
            app.dependency_overrides[get_current_user] = lambda: owner
            assert client.patch(settings, json={"speech_controls": {}}).json()["speech_controls"] == defaults
    finally:
        app.dependency_overrides.clear()
