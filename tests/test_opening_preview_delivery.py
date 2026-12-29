"""Opening previews over the real streaming SDK and a local HTTP socket."""

import asyncio
import json
import threading
from uuid import uuid4

import pytest

from src.ai.budgets import ABSOLUTE_MAX_NARRATIVE_CHARS
from src.api.routers import character
from src.game.character_creation import CharacterCreator
from tests.test_opening_singleflight import _events, _request, _wire

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

INTRO = "于谦收起舆图。"
CUT = "风" * 48 + "正要"
TAIL = "他循着马蹄印走到桥头。"


@pytest.fixture
def opening():
    req = _request().model_copy(update={"life_vision": uuid4().hex})
    key = character._build_opening_story_cache_key(req)
    try:
        yield req, key
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)


@pytest.mark.parametrize(
    "reply,allowed",
    [
        (INTRO + "夜" * 80 + CUT, ""),
        (json.dumps({"opening_story": INTRO + CUT}, ensure_ascii=False), ""),
        (CUT, ""),
        (INTRO + CUT, INTRO),
        ([INTRO[:2], INTRO[2:] + CUT], INTRO),
    ],
    ids=["held", "envelope", "unfinished", "one-packet", "split-packet"],
)
async def test_rejected_opening_never_sends_the_withheld_tail(monkeypatch, opening, reply, allowed):
    req, key = opening
    with _wire(monkeypatch, reply, TAIL) as calls:
        rows = await _events(await character.generate_opening_story(req))
        assert rows[-1] == ("error", {"error": "Opening story appears truncated"})
        assert not any(kind == "complete" for kind, _ in rows)
        assert "".join(text for kind, text in rows if kind == "story") == allowed
        assert character._opening_story_cache[key]["result"] is None
        fresh = await _events(await character.generate_opening_story(req))
    assert fresh[-1] == ("complete", {"full_story": TAIL}) and len(calls) == 2


@pytest.mark.parametrize("slow", [False, True])
@pytest.mark.parametrize("case", ["truncated", "repaired", "failed_edit", "unsafe", "success"])
async def test_only_an_accepted_opening_finishes_the_preview(monkeypatch, opening, slow, case):
    req, key = opening
    release = threading.Event()
    overflow = "雨" * 530 + "。"
    rest = {"truncated": CUT, "unsafe": "点击存档。", "success": TAIL}.get(case, overflow)
    edits = {"repaired": [INTRO + TAIL], "failed_edit": [400]}.get(case, [])
    with _wire(monkeypatch, [INTRO, release, rest], *edits) as calls:
        owner = await character.generate_opening_story(req)
        try:
            assert "preparing" in await owner.body_iterator.__anext__()
            first = await asyncio.wait_for(owner.body_iterator.__anext__(), 5)
            assert f"event: story\ndata: {json.dumps(INTRO, ensure_ascii=False)}\n\n" == first
            job = character._opening_story_cache[key]["job"]
            subscriber = await character.generate_opening_story(req)
            assert "preparing" in await subscriber.body_iterator.__anext__()
            shared = asyncio.create_task(_events(subscriber))
            reader = None if slow else asyncio.create_task(_events(owner))
            await asyncio.sleep(0)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.wrap_future(job.result), 5)
        following = await asyncio.wait_for(shared, 5)
        remaining = await _events(owner) if reader is None else await asyncio.wait_for(reader, 5)
        if case in ("success", "repaired"):
            end = ("complete", {"full_story": INTRO + TAIL})
            assert remaining == [("story", TAIL), end]
            assert following == [("story", INTRO + TAIL), end]
            replay = await _events(await character.generate_opening_story(req))
            assert replay == [("status", {"phase": "cached"}), *following]
        else:
            assert [kind for kind, _ in remaining] == ["error"]
            assert remaining == following
            assert character._opening_story_cache[key]["result"] is None
        assert len(calls) == 1 + len(edits)


async def test_non_api_opening_callback_still_receives_the_entire_story(monkeypatch, opening):
    req, _ = opening
    chunks = []
    with _wire(monkeypatch, [INTRO, TAIL]) as calls:
        full = await asyncio.to_thread(
            CharacterCreator(language=req.language).generate_opening_story,
            req.character_settings, req.player_name, req.life_vision, stream_callback=chunks.append,
        )
    assert "".join(chunks) == full == INTRO + TAIL and len(calls) == 1


@pytest.mark.parametrize("reason", ["length", "content_filter", None])
async def test_abnormal_finish_keeps_the_unfinished_fragment_private(monkeypatch, opening, reason):
    from config.settings import settings
    from tests.test_story_policy_shadow_contract import local_provider

    req, key = opening
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
    with local_provider((INTRO + CUT, reason), ("", "content_filter")) as (generator, calls):
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-only")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", str(generator.ai_client.client.base_url))
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1][0] == "error" and character._opening_story_cache[key]["result"] is None
    assert [text for kind, text in rows if kind == "story"] == [INTRO]
    assert len(calls) == (2 if reason == "length" else 1)


@pytest.mark.parametrize(
    "replies",
    [
        ("请点击存档。",),
        (["请点击", "存档。"],),
        (INTRO + "雨" * 530 + "。", 400),
        ("风" + " " * ABSOLUTE_MAX_NARRATIVE_CHARS + "响。", 400),
    ],
    ids=["command", "split-command", "overlong", "absolute-limit"],
)
async def test_invalid_first_packet_cannot_supply_a_preview(monkeypatch, opening, replies):
    req, key = opening
    with _wire(monkeypatch, *replies) as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1][0] == "error" and character._opening_story_cache[key]["result"] is None
    assert not any(kind in {"story", "complete"} for kind, _ in rows)
    assert len(calls) == len(replies)


async def test_english_word_boundary_preview_does_not_wait_for_the_provider_to_stop(monkeypatch):
    req = _request("en").model_copy(update={"life_vision": uuid4().hex})
    key = character._build_opening_story_cache_key(req)
    release = threading.Event()
    prefix, tail = "The door ", "opened. Mara went inside."
    try:
        with _wire(monkeypatch, [prefix, release, tail]) as calls:
            owner = await character.generate_opening_story(req)
            try:
                assert "preparing" in await owner.body_iterator.__anext__()
                first = await asyncio.wait_for(owner.body_iterator.__anext__(), 3)
                assert first == f"event: story\ndata: {json.dumps(prefix)}\n\n"
            finally:
                release.set()
            assert await _events(owner) == [("story", tail), ("complete", {"full_story": prefix + tail})]
            assert len(calls) == 1
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)
