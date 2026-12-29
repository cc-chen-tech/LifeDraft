"""Opening SSE ownership through the real provider stream parser and service."""

import asyncio
import json
import logging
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
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(dict(body, read_timeout=self.headers.get("x-stainless-read-timeout")))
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
async def test_only_one_active_opening_survives_disconnect_and_reconnect(monkeypatch, age, caplog):
    caplog.set_level(logging.INFO, logger="story.delivery")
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
    records = [r for r in caplog.records if r.name == "story.delivery"]
    jobs = [r for r in records if r.event == "story_delivery"]
    assert len(jobs) == jobs[0].calls == jobs[0].prose_calls == 1
    # The first reader disconnected before reaching a terminal result.
    assert [r.source for r in records if r.event == "story_wait"] == ["shared", "existing"]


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
async def test_opening_outage_delivers_once_then_allows_model_recovery(
    monkeypatch, language, recovered, caplog
):
    caplog.set_level(logging.INFO, logger="story.delivery")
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
    records = [r for r in caplog.records if r.name == "story.delivery"]
    jobs = [r for r in records if r.event == "story_delivery"]
    assert [(job.body_source, job.calls) for job in jobs] == [("template", 1), ("model", 1)]
    assert [r.source for r in records if r.event == "story_wait"] == [
        "generated", "generated", "existing"
    ]


@pytest.mark.parametrize("timeout", [10.0, 180.0])
async def test_opening_sdk_inherits_the_shorter_singleflight_deadline(monkeypatch, timeout):
    monkeypatch.setattr(character, "OPENING_STORY_HARD_TIMEOUT", timeout)
    story = "于谦收起舆图。"
    with _wire(monkeypatch, story) as calls:
        rows = await _events(await character.generate_opening_story(_request()))
    assert rows[-1] == ("complete", {"full_story": story})
    assert len(calls) == 1
    assert 0 < float(calls[0]["read_timeout"]) <= min(timeout, 120)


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


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("source", ["origin", "projected", "legacy"])
@pytest.mark.parametrize("start", ["2026-09-10", "2028-02-29", "1421-07-31"])
async def test_opening_follows_the_same_start_day_as_gameplay(monkeypatch, start, source, language):
    from copy import deepcopy

    from src.game.daily_timeline import build_daily_timeline
    from src.game.story_origin import project_story_origin

    origin = {
        "revision": 2, "start_date": start, "starting_age": 28,
        "era_description": "沿海港口" if language == "zh" else "Coastal port",
        "world_context": "港口以航运为生" if language == "zh" else "A shipping port",
        "life_stage_description": "绘图师" if language == "zh" else "Cartographer",
    }
    profile = project_story_origin({}, origin)
    if source == "origin":
        profile.update(era={"year": 2011, "month": 1, "era_description": "StaleProfile"},
                       age={"age": 77}, start_date="2011-01-01")
    elif source == "legacy":
        profile.pop("story_origin")
    original = deepcopy(profile)
    req = _request(language).model_copy(update={"character_settings": profile})
    answer = "于谦收起舆图。" if language == "zh" else "Mara rolled up the map."
    with _wire(monkeypatch, answer) as calls:
        for _ in range(2):
            rows = await _events(await character.generate_opening_story(req))
            assert rows[-1] == ("complete", {"full_story": answer})
        assert rows[0] == ("status", {"phase": "cached"})
    assert profile == original
    call, = calls
    prompt = call["messages"][-1]["content"]
    expected = build_daily_timeline(start_date=start, day_index=0)["current_date"]
    assert expected in prompt
    assert ("年龄：28岁" if language == "zh" else "Age: 28") in prompt
    assert origin["era_description"] in prompt and origin["world_context"] in prompt
    assert all(part not in prompt for part in ("StaleProfile", "2011", "Week 1", "1月第1周", "第1周"))


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("source", ["origin", "legacy"])
async def test_invalid_opening_date_never_publishes_or_caches_another_date(monkeypatch, language, source):
    profile = {"start_date": "2026-02-29", "era": {"year": 2026}}
    if source == "origin":
        profile.update(story_origin={"start_date": "2026-02-29", "revision": 1}, start_date="2026-01-01")
    req = _request(language).model_copy(update={"character_settings": profile})
    key = character._build_opening_story_cache_key(req)
    with _wire(monkeypatch, "Empty day.") as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert not calls
    assert rows[-1][0] == "error" and all(name not in ("complete", "story") for name, _ in rows)
    assert not character._opening_story_cache.get(key, {}).get("result")


@pytest.mark.parametrize("language", ["zh", "en"])
async def test_legacy_era_month_remains_available_without_an_exact_day(monkeypatch, language):
    req = _request(language).model_copy(update={"character_settings": {"era": {"year": 1421, "start_month": 9}}})
    with _wire(monkeypatch, "于谦收起舆图。" if language == "zh" else "Mara folded the map.") as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1][0] == "complete"
    request, = calls
    prompt = request["messages"][-1]["content"]
    assert ("1421年9月第1周" if language == "zh" else "Year 1421, Month 9, Week 1") in prompt
    assert "1421-09-01" not in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
async def test_legacy_exact_date_supersedes_stale_modern_era_in_every_prompt_section(monkeypatch, language):
    profile = {"start_date": "1421-03-21", "era": {"year": 2024, "month": 12}}
    req = _request(language).model_copy(update={"character_settings": profile})
    with _wire(monkeypatch, "于谦收起舆图。" if language == "zh" else "Mara folded the map.") as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1][0] == "complete"
    call, = calls
    prompt = call["messages"][-1]["content"]
    assert "1421-03-21" in prompt
    assert not any(cue in prompt for cue in ("2024", "现实主义世界边界", "modern/contemporary realism"))
    assert profile["era"] == {"year": 2024, "month": 12}


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("era", ["historic", "modern", "requested_future"])
async def test_opening_prompt_limits_description_without_changing_the_requested_conflict(
    monkeypatch, language, era
):
    modern = era == "modern"
    year = {"historic": 1421, "modern": 1988, "requested_future": 2090}[era]
    background = "海港" if language == "zh" else "Harbour"
    if modern:
        background = "现代都市写实" if language == "zh" else "Contemporary realism"
    if era == "requested_future":
        background = "科幻海港" if language == "zh" else "Sci-fi harbour"
    cast = "沈云" if language == "zh" else "Robin"
    player = "魏宁" if language == "zh" else "Mara"
    # A key person's company does not establish the century of the story.
    profile = {
        "era": {"year": year, "era_description": background},
        "relationships": {"key_people": [
            {"name": cast, "role": "船行公司" if language == "zh" else "Shipping company"}
        ]},
        "gender": {"gender": "女" if language == "zh" else "female"},
    }
    vision = ("我想查清舆图失窃的真相。" if language == "zh"
              else "I want to find the missing harbour map.")
    req = _request(language).model_copy(update={
        "character_settings": profile, "life_vision": vision, "player_name": player,
    })
    reply = "魏宁问沈云：“我能看看那张图吗？”" if language == "zh" else 'Mara asked Robin, "May I see it?"'
    with _wire(monkeypatch, reply) as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1] == ("complete", {"full_story": reply})
    request, = calls
    prompt = request["messages"][-1]["content"]
    assert all(fragment in prompt for fragment in (player, cast, str(year), vision, "300-400"))
    assert prompt.count(player) == 1 and prompt.count(vision) == 1
    assert "狄仁杰" not in prompt and "调查记者" not in prompt and "武侠押镖" not in prompt
    if language == "zh":
        assert "旁白用第三人称" in prompt and "对白" in prompt and "书信" in prompt
        assert "保留其中明确的职业、时代、核心矛盾和叙事人称" not in prompt
        assert "无需逐项" in prompt and "人生愿景硬约束" in prompt
        assert "2020年代常识" not in prompt and ("现实主义世界边界" in prompt) == modern
        assert "只返回故事文本" in prompt and "绝不超过400字" in prompt
    else:
        assert "third-person narration" in prompt and "letters" in prompt and "dialogue" in prompt
        assert "central conflict" in prompt and "one scene" in prompt
        assert "2020s common sense" not in prompt
        assert ("Realistic Modern World Boundary" in prompt) == modern
        assert "Return only the story text" in prompt and "Never exceed 400 words" in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize(
    "era",
    [
        {"year": 2090, "era_description": "Science fiction on a lunar colony"},
        {"year": 1851, "era_description": "Victorian London"},
        {"year": 2024, "era_description": "An orbital outpost"},
        {"year": 1988, "era_description": "Harbour"},
        {},
    ],
)
async def test_opening_world_is_not_selected_by_someone_elses_job(monkeypatch, language, era):
    req = _request(language)
    replies = ["魏宁收起信。" if language == "zh" else "Mara folded the letter."] * 2
    with _wire(monkeypatch, *replies) as calls:
        for role in ("Guard", "Officer at a shipping company 现代公司"):
            profile = {
                "era": era,
                "relationships": {"key_people": [{"name": "Robin", "role": role}]},
            }
            rows = await _events(await character.generate_opening_story(
                req.model_copy(update={"character_settings": profile})
            ))
            assert rows[-1][0] == "complete"
    assert len(calls) == 2
    for call in calls:
        prompt = call["messages"][-1]["content"]
        assert "现实主义世界边界" not in prompt
        assert "Realistic Modern World Boundary" not in prompt
        assert "Night City" not in prompt
        if not era:
            assert "2024" not in prompt
