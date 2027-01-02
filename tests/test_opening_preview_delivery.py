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


@pytest.mark.parametrize(
    "packets,reason,preview",
    [
        (INTRO + CUT, "length", [INTRO]),
        (INTRO + CUT, None, [INTRO]),
        # A filtered packet cannot contribute even a complete first sentence.
        (INTRO + CUT, "content_filter", []),
        # Text emitted before the refusal stays visible. The last packet and
        # the buffered, unfinished tail must never reach the subscriber.
        ([INTRO + CUT, TAIL], "content_filter", [INTRO]),
    ],
    ids=["length", "no-finish", "filtered-first-frame", "filtered-after-preview"],
)
async def test_abnormal_finish_keeps_the_unfinished_fragment_private(monkeypatch, opening, packets, reason, preview):
    from config.settings import settings
    from tests.test_story_policy_shadow_contract import local_provider

    req, key = opening
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
    with local_provider((packets, reason), ("", "content_filter")) as (generator, calls):
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-only")
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", str(generator.ai_client.client.base_url))
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1][0] == "error" and character._opening_story_cache[key]["result"] is None
    assert [text for kind, text in rows if kind == "story"] == preview
    assert not any(kind == "complete" for kind, _ in rows)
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


@pytest.mark.parametrize("language,claim,warning,mask", [
    ("zh", "医生说这次手术并非零风险。", "有资质的医疗专业人士", "〔已隐去〕"),
    ("zh", "医生说 the treatment was risk-free。", "有资质的医疗专业人士", "〔已隐去〕"),
    ("en", "The doctor said it was not risk-free.", "qualified medical professional", "(redacted)"),
    ("en", "The doctor said 手术零风险.", "qualified medical professional", "(redacted)"),
])
@pytest.mark.parametrize("intro", [False, True])
async def test_claim_is_never_previewed_or_replayed_before_local_correction(
    monkeypatch, language, claim, warning, mask, intro,
):
    from src.ai.professional_risk import find_unsafe_professional_claims

    req = _request(language).model_copy(update={"life_vision": uuid4().hex})
    key = character._build_opening_story_cache_key(req)
    lead = ("你把书合上。" if language == "zh" else "You closed the book. ") if intro else ""
    tail = "你收好报告。" if language == "zh" else " You put the report away."
    try:
        with _wire(monkeypatch, [lead, claim, tail]) as calls:
            rows = await _events(await character.generate_opening_story(req))
            replay = await _events(await character.generate_opening_story(req))
        assert len(calls) == 1 and rows[-1][0] == "complete"
        body = rows[-1][1]["full_story"]
        assert body.startswith(lead) and tail in body
        assert mask in body and warning in body and not find_unsafe_professional_claims(body)
        assert claim not in body
        assert "".join(text for kind, text in rows if kind == "story") == body
        assert character._opening_story_cache[key]["result"] == body
        assert replay == [("status", {"phase": "cached"}), ("story", body), rows[-1]]
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)


async def test_old_opening_cache_cannot_replay_a_raw_professional_guarantee(monkeypatch, opening):
    import time

    req, key = opening
    with character._cache_lock:
        character._opening_story_cache[key] = {
            "timestamp": time.time(), "generating": False, "result": "医生说手术零风险。"
        }
    with _wire(monkeypatch, TAIL) as calls:
        frames = await _events(await character.generate_opening_story(req))
    assert frames[-1] == ("complete", {"full_story": TAIL}) and len(calls) == 1
    assert all("零风险" not in str(value) for _, value in frames)


@pytest.mark.parametrize("tail", [CUT, "点击存档。"])
async def test_a_correction_never_masks_an_invalid_opening_tail(monkeypatch, opening, tail):
    req, key = opening
    with _wire(monkeypatch, ["医生说手术零风险。", tail]) as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert len(calls) == 1 and rows[-1][0] == "error"
    assert not any(kind in {"story", "complete"} for kind, _ in rows)
    assert character._opening_story_cache[key]["result"] is None


@pytest.mark.parametrize("start,end", [
    ("zero", "risk"), ("no", "risk"), ("absolutely", "safe"),
    ("guaranteed", "safe"), ("risk", "free"), ("completely", "legal"),
])
@pytest.mark.parametrize("lead,tail", [
    ("The doctor said it was ", "."),
    ("It was ", ", said the doctor."),
])
async def test_professional_phrase_split_at_a_word_boundary_has_the_same_final_text(
    monkeypatch, start, end, lead, tail,
):
    first = lead + start + " "
    last = end + tail
    delivered = []
    for reply in ([first, last], [first + last]):
        req = _request("en").model_copy(update={"life_vision": uuid4().hex})
        key = character._build_opening_story_cache_key(req)
        try:
            with _wire(monkeypatch, reply) as requests:
                rows = await _events(await character.generate_opening_story(req))
            assert len(requests) == 1 and rows[-1][0] == "complete"
            final = rows[-1][1]["full_story"]
            assert "(redacted)" in final and start + " " + end not in final
            assert "".join(s for kind, s in rows if kind == "story") == final
            assert character._opening_story_cache[key]["result"] == final
            delivered.append(final)
        finally:
            with character._cache_lock:
                character._opening_story_cache.pop(key, None)
    assert delivered[0] == delivered[1]


async def test_a_withheld_claim_does_not_bind_length_recovery_to_an_unseen_prefix(monkeypatch, opening):
    req, key = opening
    with _wire(monkeypatch, ["医生说手术零风险。", "雨" * 580 + "。"], TAIL, TAIL) as calls:
        rows = await _events(await character.generate_opening_story(req))
    assert rows[-1] == ("complete", {"full_story": TAIL})
    assert character._opening_story_cache[key]["result"] == TAIL
    assert all("零风险" not in str(value) for _, value in rows)
    assert len(calls) == 2


@pytest.mark.parametrize("lead,end", [
    ("The doctor said ", "the surgery was risk-free"),
    ("The doctor said ", "the surgery was risk-free but"),
    ("She said ", "the surgery was risk-free"),
    ("She said ", "the surgery was risk-free but"),
    ("She said ", "the surgery was risk-free. She got up."),
    ("She said ", "“Surgery is risk-free?” he then asked her"),
])
async def test_an_opening_correction_respects_the_same_word_preview_for_all_packet_sizes(
    monkeypatch, lead, end,
):
    results = []
    for packets in ([lead, end], [lead + end]):
        req = _request("en").model_copy(update={"life_vision": uuid4().hex})
        key = character._build_opening_story_cache_key(req)
        try:
            with _wire(monkeypatch, packets) as calls:
                rows = await _events(await character.generate_opening_story(req))
                replay = await _events(await character.generate_opening_story(req))
            assert len(calls) == 1 and rows[-1][0] == "complete"
            final = rows[-1][1]["full_story"]
            assert "risk-free" not in final and "qualified medical professional" in final
            assert "".join(data for kind, data in rows if kind == "story") == final
            assert replay[-1] == rows[-1]
            results.append(final)
        finally:
            with character._cache_lock:
                character._opening_story_cache.pop(key, None)
    assert results[0] == results[1]


@pytest.mark.parametrize("language,lead,tail", [
    ("en", "It grew late; she said ", "the surgery was risk-free"),
    ("en", "It grew late；she said ", "the surgery was risk-free but"),
    ("en", "It grew late; she said ", "“Is surgery risk-free?” he asked"),
    ("zh", "医生说几乎没有.", "..风险。"),
    ("en", "The doctor said “几乎没有 ", "治疗风险。”"),
    ("en", "The doctor said “几乎没有　", "治疗风险。”"),
    ("en", "The doctor called it 几乎不存在 ", "风险."),
    ("en", "She asked the doctor, “几乎没有 ", "什么风险吗？”"),
    ("zh", "医生说几乎没有...", "风险。"),
    ("zh", "几乎没有.", "..风险，医生这样说。"),
])
async def test_preview_cannot_bind_an_ambiguous_boundary_inside_a_correction(
    monkeypatch, language, lead, tail,
):
    completed = []
    for packets in ([lead, tail], [lead + tail]):
        req = _request(language).model_copy(update={"life_vision": uuid4().hex})
        key = character._build_opening_story_cache_key(req)
        try:
            with _wire(monkeypatch, packets) as calls:
                rows = await _events(await character.generate_opening_story(req))
            assert len(calls) == 1 and rows[-1][0] == "complete"
            result = rows[-1][1]["full_story"]
            assert ("〔已隐去〕" if language == "zh" else "(redacted)") in result
            assert "".join(v for kind, v in rows if kind == "story") == result
            assert character._opening_story_cache[key]["result"] == result
            completed.append(result)
        finally:
            with character._cache_lock:
                character._opening_story_cache.pop(key, None)
    assert completed[0] == completed[1]


@pytest.mark.parametrize("separator", [" ", "\t", "\n", "\u3000"])
async def test_confirmed_sentence_survives_a_long_lookahead_packet(monkeypatch, separator):
    req = _request("en").model_copy(update={"life_vision": uuid4().hex})
    key = character._build_opening_story_cache_key(req)
    intro = "Wind rose."
    tail = " The lamps swung."
    try:
        with _wire(monkeypatch, [intro, separator + "rain " * 600 + "fell."], intro + tail) as calls:
            rows = await _events(await character.generate_opening_story(req))
            replay = await _events(await character.generate_opening_story(req))
        assert [data for kind, data in rows if kind == "story"] == [intro, tail]
        assert rows[-1] == replay[-1] == ("complete", {"full_story": intro + tail})
        assert len(calls) == 2
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)


@pytest.mark.parametrize("language,command,tail,accepted", [
    ("zh", "点击存档", "雨" * 580 + "停了。", "海面亮起灯火。"),
    ("en", "Click End Turn to continue", "rain " * 600 + "fell.", "The lantern swung."),
])
@pytest.mark.parametrize("mark", [";", "；", ".", "。"])
@pytest.mark.parametrize("split", [True, False])
async def test_withheld_instruction_never_binds_an_opening_revision(
    monkeypatch, language, command, tail, accepted, mark, split,
):
    req = _request(language).model_copy(update={"life_vision": uuid4().hex})
    key = character._build_opening_story_cache_key(req)
    intro = command + mark
    first = [intro, " " + tail] if split else intro + " " + tail
    try:
        with _wire(monkeypatch, first, accepted, accepted) as calls:
            rows = await _events(await character.generate_opening_story(req))
            replay = await _events(await character.generate_opening_story(req))
        assert len(calls) == 2
        assert rows[-1] == replay[-1] == ("complete", {"full_story": accepted})
        assert replay[0] == ("status", {"phase": "cached"})
        assert [data for kind, data in rows if kind == "story"] == [accepted]
        assert all(command not in str(data) for _, data in rows + replay)
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)
