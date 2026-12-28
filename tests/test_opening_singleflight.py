"""Opening SSE ownership through the real provider stream parser and service."""

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from config.settings import settings
from src.api.routers import character
from src.api.schemas import OpeningStoryRequest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(character, "_opening_story_cache", {})


def _request(language="zh"):
    return OpeningStoryRequest(
        character_settings={"era": {"year": 1421}},
        player_name="于谦" if language == "zh" else "Mara",
        life_vision="绘制舆图" if language == "zh" else "Draw a map",
        language=language,
    )


async def _events(response):
    rows = []
    async for frame in response.body_iterator:
        event, data = frame.rstrip().splitlines()
        rows.append((event.split(": ", 1)[1], json.loads(data.split(": ", 1)[1])))
    return rows


@pytest.mark.parametrize("language", ["zh", "en"])
async def test_cancelled_before_worker_does_not_reserve_an_opening(language):
    req = _request(language)
    stream = await character.generate_opening_story(req)
    assert "preparing" in await anext(stream.body_iterator)
    await stream.body_iterator.aclose()
    key = character._build_opening_story_cache_key(req)
    assert not character._opening_story_cache.get(key, {}).get("generating")
    again = await character.generate_opening_story(req)
    assert "preparing" in await anext(again.body_iterator)
    await again.body_iterator.aclose()


@contextmanager
def _wire(monkeypatch, *replies):
    """Stream real SDK responses across a local socket, including disconnects."""
    calls = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            item = replies[len(calls) - 1] if len(calls) <= len(replies) else 400
            if isinstance(item, int):
                self.send_error(item)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            parts = item if isinstance(item, list) else [item]
            for i, part in enumerate(parts):
                if isinstance(part, threading.Event):
                    assert part.wait(10)
                    continue
                choice = {"index": 0, "delta": {"content": part},
                          "finish_reason": "stop" if i + 1 == len(parts) else None}
                chunk = {"id": "fixture", "model": calls[-1]["model"], "created": 1,
                         "object": "chat.completion.chunk", "choices": [choice]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-test-only")
        monkeypatch.setattr(settings, "OPENAI_MODEL", "deepseek-v4-flash")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield calls
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("age", [0, 75])
async def test_only_one_active_opening_survives_disconnect_and_reconnect(monkeypatch, age):
    req = _request()
    key = character._build_opening_story_cache_key(req)
    release = threading.Event()
    with _wire(monkeypatch, ["于谦收起舆图。", release, "他循着马蹄印走到桥头。"]) as calls:
        first = await character.generate_opening_story(req)
        try:
            assert "preparing" in await anext(first.body_iterator)
            assert "于谦收起舆图。" in await asyncio.wait_for(anext(first.body_iterator), 5)
            await first.body_iterator.aclose()
            with character._cache_lock:
                character._opening_story_cache[key]["timestamp"] -= age
            second = await character.generate_opening_story(req)
            assert "status" in await anext(second.body_iterator)
            follower = asyncio.create_task(_events(second))
            await asyncio.sleep(0)
        finally:
            release.set()
        rows = await asyncio.wait_for(follower, 5)
        again = await _events(await character.generate_opening_story(req))
    expected = "于谦收起舆图。他循着马蹄印走到桥头。"
    assert len(calls) == 1
    assert "".join(s for event, s in rows if event == "story") == expected
    assert rows[-1] == again[-1] == ("complete", {"full_story": expected})
    assert again[0] == ("status", {"phase": "cached"})


async def test_replaced_opening_cannot_publish_or_overwrite_a_newer_result(monkeypatch):
    req = _request()
    key = character._build_opening_story_cache_key(req)
    release = threading.Event()
    newer = "于谦已经走到了河对岸。"
    with _wire(monkeypatch, ["于谦收起舆图。", release, "他循着马蹄印走到桥头。"]) as calls:
        first = await character.generate_opening_story(req)
        try:
            assert "preparing" in await anext(first.body_iterator)
            assert "于谦收起舆图。" in await asyncio.wait_for(anext(first.body_iterator), 5)
            with character._cache_lock:
                character._opening_story_cache[key] = {
                    "generating": False,
                    "result": newer,
                    "timestamp": time.time(),
                }
        finally:
            release.set()
        rows = await _events(first)
    assert len(calls) == 1
    assert [event for event, _ in rows] == ["error"]
    assert character._opening_story_cache[key]["result"] == newer


@pytest.mark.parametrize(
    "language,invalid,replacement",
    [
        ("zh", "点击存档。", "她终于完成了任务。"),
        ("en", "Click End Turn to continue.", "She turned the key."),
        ("zh", "   ", "将军命他相机行事。"),
    ],
)
async def test_invalid_opening_cannot_be_replayed_or_committed(
    monkeypatch, language, invalid, replacement
):
    req = _request(language)
    key = character._build_opening_story_cache_key(req)
    character._opening_story_cache[key] = {
        "generating": False,
        "result": invalid,
        "timestamp": time.time(),
    }
    with _wire(monkeypatch, invalid, replacement) as calls:
        first = await _events(await character.generate_opening_story(req))
        assert not any(k == "complete" for k, _ in first)
        assert not character._opening_story_cache[key]["result"]
        second = await _events(await character.generate_opening_story(req))
        third = await _events(await character.generate_opening_story(req))
    assert second[-1] == third[-1] == ("complete", {"full_story": replacement})
    assert third[0] == ("status", {"phase": "cached"})
    assert len(calls) == 2


@pytest.mark.parametrize("error", [None, "Generation timeout"])
async def test_all_subscriber_callbacks_run_after_cache_commit_and_unlock(error):
    key = character._build_opening_story_cache_key(_request())
    job = character._OpeningJob(key, 60)
    with character._cache_lock:
        character._opening_story_cache[key] = {"job": job, "generating": True}
    notifications = []

    def done(future):
        entry = character._opening_story_cache[key]
        notifications.append((
            character._cache_lock.locked(), entry["generating"], entry["result"], future.result(),
        ))

    job.result.add_done_callback(done)
    job.result.add_done_callback(done)
    job.finish("于谦收起舆图。", error)
    job.finish("迟到的结果。", None)
    story = None if error else "于谦收起舆图。"
    assert notifications == [(False, False, story, (story or "", error))] * 2
    assert character._opening_story_cache[key]["result"] == story


@pytest.mark.parametrize("language,recovered", [("zh", "于谦在城门边展开了舆图。"), ("en", "Mara unfolded the map.")])
async def test_opening_outage_delivers_once_then_allows_model_recovery(monkeypatch, language, recovered):
    req = _request(language)
    key = character._build_opening_story_cache_key(req)
    with _wire(monkeypatch, 400, recovered) as calls:
        first = await _events(await character.generate_opening_story(req))
        assert first[-1][0] == "complete" and first[-1][1]["full_story"] != recovered
        assert not character._opening_story_cache[key]["result"]
        second = await _events(await character.generate_opening_story(req))
        third = await _events(await character.generate_opening_story(req))
    assert first[-1][1]["used_fallback"] is True
    assert second[-1] == third[-1] == ("complete", {"full_story": recovered})
    assert third[0] == ("status", {"phase": "cached"})
    assert len(calls) == 2 and all(call["stream"] for call in calls)


@pytest.mark.parametrize("finished", [True, False])
async def test_opening_deadline_belongs_to_the_producer_not_the_reader(monkeypatch, finished):
    req = _request()
    key = character._build_opening_story_cache_key(req)
    release = threading.Event()
    first, tail = "于谦收起舆图。", "他循着马蹄印走到桥头。"
    newer = "他沿着河岸去找守卫。"
    with _wire(monkeypatch, [first, release, tail], newer) as calls:
        stream = await character.generate_opening_story(req)
        try:
            assert "preparing" in await anext(stream.body_iterator)
            assert first in await asyncio.wait_for(anext(stream.body_iterator), 5)
            with character._cache_lock:
                job = character._opening_story_cache[key]["job"]
            if finished:
                release.set()
                await asyncio.wait_for(asyncio.wrap_future(job.result), 5)
            # Advance only this job past the read deadline, never the global clock.
            job.deadline = time.monotonic() - 1
            remaining = await _events(stream)
            replay = await _events(await character.generate_opening_story(req))
        finally:
            release.set()
    if finished:
        assert remaining == [("story", tail), ("complete", {"full_story": first + tail})]
        assert replay[-1] == remaining[-1] and len(calls) == 1
    else:
        assert remaining == [("error", {"error": "Generation timeout"})]
        assert replay[-1] == ("complete", {"full_story": newer}) and len(calls) == 2


async def test_expired_opening_does_not_start_a_provider_request(monkeypatch):
    monkeypatch.setattr(character, "OPENING_STORY_HARD_TIMEOUT", 0.0)
    with _wire(monkeypatch, "她走下了城楼。") as calls:
        previous = set(threading.enumerate())
        rows = await _events(await character.generate_opening_story(_request()))
        # The response may close before a mistakenly launched producer opens its socket.
        for worker in set(threading.enumerate()) - previous:
            if worker.daemon:
                worker.join(timeout=3)
    assert rows[-1] == ("error", {"error": "Generation timeout"})
    assert not calls and all(kind != "complete" for kind, _ in rows)
