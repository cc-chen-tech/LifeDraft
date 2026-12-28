"""Exercise throttling at the MiniMax WebSocket boundary and the voice job boundary."""

import json
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from src.observability.model_telemetry import classify_model_error
from src.services import minimax_story_tts_provider as tts
from src.services.minimax_config import MiniMaxConfig
from src.services.story_voice_reading import StoryVoiceReadingService
from src.services.story_voice_repository import StoryVoiceReadingRepository
from tests.test_minimax_tts_receive_deadlines import provider_server
from tests.test_story_voice_recovery import request, voice_db as _voice_db

voice_db = _voice_db
pytestmark = pytest.mark.unit


@pytest.fixture
def clock(monkeypatch):
    # Keep the monotonic clock domain, but make whole-second waits exact
    # even if the host clock crosses a power of two during the test.
    now = [float(int(time.monotonic()))]

    def sleep(seconds):
        assert 0 < seconds <= 5
        now[0] += seconds

    fake = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(tts, "time", fake)
    monkeypatch.delenv("MINIMAX_E2E_LOCAL_AUDIO", raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.delenv("MINIMAX_TTS_RPM", raising=False)
    monkeypatch.setattr(tts, "_scene_gate", tts.SceneRateGate())
    return fake


def provider(tmp_path, url):
    config = MiniMaxConfig.from_env(
        env={"MINIMAX_API_KEY": "test", "MINIMAX_TTS_WEBSOCKET_URL": url},
        voice_asset_dir=tmp_path,
    )
    return tts.MiniMaxTTSProvider(config=config)


def socket_handler(reply):
    def handler(socket):
        socket.send(json.dumps({"event": "connected_success"}))
        socket.recv()
        socket.send(json.dumps({"event": "task_started"}))
        text = json.loads(socket.recv())["text"]
        result = reply(text)
        if isinstance(result, int):
            socket.send(json.dumps({"event": "task_failed", "base_resp": {"status_code": result}}))
        else:
            words = [
                {"word_begin": 0, "word_end": 3, "time_begin": 12, "time_end": 70},
                {"word_begin": 3, "word_end": len(text), "time_begin": 82, "time_end": 180},
            ]
            data = {"audio": result.hex(), "subtitle": {"timestamped_words": words}}
            socket.send(json.dumps({"data": data, "is_final": True}))
            socket.recv()

    return handler


@pytest.fixture
def sample():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg required for MP3 assembly")
    return subprocess.check_output(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=32000:cl=mono",
            "-t",
            "0.2",
            "-f",
            "mp3",
            "pipe:1",
        ],
        timeout=5,
    )


def test_throttled_clip_resumes_in_same_job_without_regenerating_ready_audio(
    tmp_path, voice_db, clock, sample
):
    requests = []

    def reply(text):
        requests.append((text, clock.monotonic()))
        return 1002 if len(requests) == 2 else sample

    with provider_server(socket_handler(reply)) as url, voice_db() as db:
        service = StoryVoiceReadingService(
            StoryVoiceReadingRepository(db), provider=provider(tmp_path / "audio", url)
        )
        job = service.request_reading(1, request())
        result = service.process_job(1, job.job_id)
        assert result.status == "ready"
        assert [s.status for s in result.segments] == ["ready"] * 3
        # A successful retry must publish its word timings with the chapter.
        assert result.segments[1].word_cues == [(12, 0), (82, 3)]
    assert [text for text, _ in requests] == [
        "第一段已经完成。",
        "第二段供应商暂时失败。",
        "第二段供应商暂时失败。",
        "第三段还没有执行。",
    ]
    assert requests[2][1] - requests[1][1] >= 3


@pytest.mark.parametrize("code", [1002, 1039, 1004])
def test_throttling_is_bounded_and_authentication_is_never_retried(tmp_path, clock, code):
    starts = []

    def reply(text):
        starts.append(clock.monotonic())
        return code

    with provider_server(socket_handler(reply)) as url:
        with pytest.raises(tts.TTSProviderUnavailableError) as caught:
            provider(tmp_path, url).synthesize_scene(
                {"text_hash": "clip", "text": "台词"}, "warm_female", 1, on_progress=lambda: None
            )
    cause = caught.value.__cause__
    assert cause.provider_code == str(code)
    if code == 1004:
        assert len(starts) == 1
    else:
        assert [later - earlier for earlier, later in zip(starts, starts[1:])] == [3, 9, 18, 30]
        assert classify_model_error(cause) == "rate_limit"
    assert not list(tmp_path.iterdir())


def test_worker_shutdown_during_cooldown_prevents_another_request(tmp_path, clock):
    start = clock.monotonic()

    def checkpoint():
        if clock.monotonic() > start:
            raise tts.TTSSynthesisCancelled("shutdown")

    with provider_server(socket_handler(lambda _: 1002)) as url:
        with pytest.raises(tts.TTSSynthesisCancelled):
            provider(tmp_path, url).synthesize_scene(
                {"text_hash": "clip", "text": "台词"}, "warm_female", 1, on_progress=checkpoint
            )
    assert not list(tmp_path.iterdir())


def test_current_chapter_and_prefetch_share_burst_allowance(tmp_path, clock):
    starts = []

    def reply(text):
        starts.append(clock.monotonic())
        return 1004

    with provider_server(socket_handler(reply)) as url:
        readers = [provider(tmp_path, url), provider(tmp_path, url)]
        for index in range(12):
            with pytest.raises(tts.TTSProviderUnavailableError):
                readers[index % 2].synthesize_scene(
                    {"text_hash": str(index), "text": "台词"},
                    "warm_female",
                    1,
                    on_progress=lambda: None,
                )
    assert len(starts) == 12
    assert starts[1] == starts[0]
    assert starts[-1] - starts[0] >= 18


def test_burst_and_refill_never_exceed_20_requests_in_a_rolling_minute(clock):
    starts = []
    for _ in range(62):
        tts._scene_gate.acquire(lambda: None)
        starts.append(clock.monotonic())
    assert all(later - earlier >= 60 for earlier, later in zip(starts, starts[20:]))
    assert starts[5] == starts[0]  # The first paragraph can still start promptly.
    assert starts[-1] - starts[0] < 190


def test_faster_handshake_does_not_put_the_next_request_in_the_previous_window(clock):
    arrivals = []
    for i in range(21):
        tts._scene_gate.acquire(lambda: None)
        # The provider counts arrivals. A new connection can be faster
        # than the one which opened the preceding minute.
        clock.sleep(0.5 if i == 0 else 0.05)
        arrivals.append(clock.monotonic())
    assert arrivals[20] - arrivals[0] >= 60


def test_account_rpm_can_be_configured_for_a_different_quota(clock, monkeypatch):
    monkeypatch.setenv("MINIMAX_TTS_RPM", "10")
    gate = tts.SceneRateGate()
    start = clock.monotonic()
    for _ in range(11):
        gate.acquire(lambda: None)
    assert 60 <= clock.monotonic() - start < 65


def test_cast_scheduling_keeps_source_without_changing_the_audio_cache_key():
    from src.services.story_cast_render import render_scene
    from src.services.story_tts_provider import DeterministicTTSProvider

    calls = []

    class Recorder(DeterministicTTSProvider):
        def synthesize_scene(self, context, voice, speed, on_progress=None):
            calls.append((context.get("source_type"), context["text_hash"]))
            return self.synthesize(context, voice, speed, on_progress)

        def assemble_scenes(self, paths, context, voice, speed, on_progress=None):
            return self.synthesize(context, voice, speed, on_progress)

    line = {"text": "出发。", "voice": "warm_female", "speed": 1.0}
    for source in ("recommended_prefetch", "current_story"):
        context = {"text": line["text"], "source_type": source, "text_hash": "same"}
        render_scene(Recorder(), context, [line], "warm_female", 1.0, lambda: None)
    assert [source for source, _ in calls] == ["recommended_prefetch", "current_story"]
    assert calls[0][1] == calls[1][1]


def test_foreground_gets_first_slot_after_shared_cooldown(tmp_path, clock, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event
    from src.services.story_cast_render import render_scene

    start = clock.monotonic()
    tts._scene_gate.defer(3)
    advance = clock.sleep
    first_waiter = Event()
    background_started = Event()
    both_waiting = Barrier(2, action=lambda: advance(3), timeout=3)

    def sleep(seconds):
        if clock.monotonic() == start:
            is_foreground = first_waiter.is_set()
            first_waiter.set()
            both_waiting.wait()
            if is_foreground:
                # Let the speculative worker wake first, although both are queued.
                background_started.wait(0.1)
        else:
            advance(seconds)

    monkeypatch.setattr(clock, "sleep", sleep)

    def read(source):
        reader = provider(tmp_path, "ws://127.0.0.1")
        client = reader.websocket_client
        waits = []

        def stop_at_socket(*args, **kwargs):
            if source == "recommended_prefetch":
                background_started.set()
            raise tts.MiniMaxBusinessError(1004)

        monkeypatch.setattr(client, "synthesize_to_file", stop_at_socket)
        line = {"text": source, "voice": "warm_female", "speed": 1.0}
        with pytest.raises(tts.TTSProviderUnavailableError):
            render_scene(
                reader,
                {"text": source, "source_type": source},
                [line],
                "warm_female",
                1.0,
                lambda: waits.append(clock.monotonic()),
            )
        return waits

    with ThreadPoolExecutor(max_workers=2) as pool:
        background = pool.submit(read, "recommended_prefetch")
        assert first_waiter.wait(3)
        current = pool.submit(read, "current_story")
        assert len(current.result(timeout=5)) < len(background.result(timeout=5))


def test_slow_quota_does_not_expire_a_healthy_prefetch(tmp_path, monkeypatch, clock, sample):
    monkeypatch.setenv("MINIMAX_TTS_RPM", "1")
    monkeypatch.setattr(tts, "_scene_gate", tts.SceneRateGate())
    start = clock.monotonic()
    arrivals = []

    def reply(text):
        arrivals.append((text, round(clock.monotonic() - start)))
        return sample

    with provider_server(socket_handler(reply)) as url:
        current, upcoming = provider(tmp_path, url), provider(tmp_path, url)

        def read(index):
            ctx = {"text_hash": str(index), "text": f"当前段落{index}。"}
            current.synthesize_scene(ctx, "warm_female", 1, on_progress=lambda: None)

        read(1)
        renewed = []

        def heartbeat():
            # The foreground queues its next clip while the prefetch waits.
            if clock.monotonic() == start:
                return
            if not renewed:
                read(2)
            renewed.append(clock.monotonic())

        ctx = {"source_type": "recommended_prefetch", "text_hash": "next", "text": "下一章预读。"}
        upcoming.synthesize_scene(ctx, "warm_female", 1, on_progress=heartbeat)
        assert len(renewed) >= 12
    assert arrivals == [("当前段落1。", 0), ("当前段落2。", 61), ("下一章预读。", 122)]
