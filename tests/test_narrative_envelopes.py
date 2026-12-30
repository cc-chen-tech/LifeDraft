"""Prose delivery contracts over a real SDK connection to a loopback server."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.cache import EventCache
from src.ai.generator import EventGenerator
from src.ai.models import GameEvent
from src.ai.story_exceptions import (
    StoryContinuationFailure,
    StoryGenerationFailure,
    StoryRewriteFailure,
)
from src.database.singletons import get_game_db
from src.game.character_creation import CharacterCreator
from src.game.daily_timeline import build_daily_timeline
from src.game.decisions import process_decision
from src.game.state import PlayerState
from src.game.story_service import StoryService

pytestmark = pytest.mark.integration
REVIEW = '{"issues":[],"should_retry":false}'
ORIGINAL = "于谦登上城楼。\n\n他伫立着久久没有说话。\n\n城外又传来一阵马蹄声。"
REWRITE = "于谦登上城楼。\n\n他展开一张旧舆图。\n\n城外又传来一阵马蹄声。"
OPTIONS = json.dumps(
    {
        "options": [
            {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
            {"text": "持剑下楼查看", "effects": {"energy": -1}},
            {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
        ]
    }
)
TIMELINE = build_daily_timeline(start_date="1421-04-10", day_index=1)
DAILY = {"timeline": TIMELINE, "timeline_version": 2, "week": 0}


@pytest.fixture(autouse=True)
def story_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "false")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@contextmanager
def loopback(
    *responses: str | tuple[str, str], quality: str = "expert"
) -> Iterator[tuple[EventGenerator, list[dict[str, Any]]]]:
    calls: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(request)
            if len(calls) > len(responses):
                self.send_error(400, "unexpected provider call")
                return
            response = responses[len(calls) - 1]
            text, finish = (response, "stop") if isinstance(response, str) else response
            base = dict(id="local", model=request["model"], created=1)
            if request.get("stream"):
                frames = []
                for part, reason in [(text[:1], None), (text[1:], finish)]:
                    choice = dict(index=0, delta=dict(content=part), finish_reason=reason)
                    chunk = dict(base, object="chat.completion.chunk", choices=[choice])
                    frames.append(f"data: {json.dumps(chunk)}\n\n")
                body = ("".join(frames) + "data: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                message = dict(role="assistant", content=text)
                choice = dict(index=0, message=message, finish_reason=finish)
                body = json.dumps(dict(base, object="chat.completion", choices=[choice])).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            gen = EventGenerator(
                api_key="local-only",
                model="deepseek-v4-flash",
                use_cache=False,
                quality_level=quality,
            )
            with gen.ai_client.require_openai_client() as client:
                client.base_url = f"http://127.0.0.1:{server.server_port}/v1"
                yield gen, calls
        finally:
            server.shutdown()
            worker.join(timeout=3)


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize("entry", ["daily", "weekly", "event"])
def test_review_never_reaches_readers_options_cache_or_save(tmp_path: Path, entry: str) -> None:
    chunks: list[str] = []
    user, game = _create_owned_fixture(language="zh", constraint_level="expert")
    state = PlayerState.model_validate(
        {"player_name": "于谦", **(DAILY if entry == "daily" else {})}
    )
    args: dict[str, Any] = dict(
        player_state=DAILY if entry == "daily" else {"week": 0},
        language="zh",
        stream_callback=chunks.append,
        character_settings={},
    )
    with loopback(REVIEW, ORIGINAL, OPTIONS) as (gen, calls):
        gen.cache = EventCache(tmp_path)
        event = (
            gen.generate_event(**args)
            if entry == "event"
            else gen.generate_round_event(**args, round_number=0, round_context="")
        )
        assert event.event_description == ORIGINAL
        assert "".join(chunks) == ORIGINAL
        assert len(calls) == 3
        assert "他伫立着久久没有说话。" in calls[-1]["messages"][-1]["content"]
        if entry == "event":
            cached = gen.cache.get(args["player_state"], "zh")
            assert cached and cached.event_description == ORIGINAL
        state.current_event_data = event.model_dump()
        db = get_game_db()
        assert db.save_game_progress(game, state)
        saved = db.load_saved_game(game, user)
        assert saved and saved["current_event_data"]["event_description"] == ORIGINAL


@pytest.mark.parametrize(
    "entry", ["opening", "continuation", "custom", "rewrite", "selection", "regenerate"]
)
def test_review_is_not_prose_across_story_operations(entry: str) -> None:
    chunks: list[str] = []
    bad = f"<replacement>{REVIEW}</replacement>" if entry == "selection" else REVIEW
    with loopback(bad, bad, bad) as (gen, calls):
        with pytest.raises(
            (ValueError, StoryContinuationFailure, StoryRewriteFailure, StoryGenerationFailure)
        ):
            if entry == "opening":
                CharacterCreator(gen, language="zh").generate_opening_story(
                    {}, "于谦", "城楼", stream_callback=chunks.append
                )
            elif entry in {"continuation", "custom"}:
                StoryService(gen).generate_story_continuation(
                    ORIGINAL, "登楼", {}, is_custom=entry == "custom", stream_callback=chunks.append
                )
            elif entry == "regenerate":
                gen.regenerate_story(DAILY, {}, "", stream_callback=chunks.append)
            else:
                selection = "他伫立着久久没有说话。" * 6 if entry == "selection" else ORIGINAL
                full_story = (
                    ORIGINAL.replace("他伫立着久久没有说话。", selection)
                    if entry == "selection"
                    else ORIGINAL
                )
                gen.rewrite_story_segment(
                    full_story,
                    selection,
                    "展开旧舆图",
                    {},
                    "",
                    player_state=DAILY,
                    stream_callback=chunks.append,
                )
        assert not chunks
        assert 1 <= len(calls) <= 3


def test_legacy_custom_result_rejects_nested_protocol_payloads() -> None:
    invalid = json.dumps(dict(effects={}, story_continuation=REVIEW))
    valid = json.dumps(dict(effects={}, story_continuation=REWRITE))
    with loopback(invalid, valid) as (gen, calls):
        result = StoryService(gen).generate_custom_choice_result(ORIGINAL, "登楼")
        assert result["story_continuation"] == REWRITE
        assert len(calls) == 2


@pytest.mark.parametrize(
    "entry", ["daily", "weekly", "event", "opening", "continuation", "rewrite", "regenerate"]
)
def test_extract_only_the_unambiguous_story_before_validation(entry: str) -> None:
    chunks: list[str] = []
    field = {
        "opening": "opening_story",
        "continuation": "story_continuation",
        "rewrite": "rewritten_story",
    }.get(entry, "event_description")
    wrapped = json.dumps({field: REWRITE}, ensure_ascii=False)
    if entry in {"weekly", "opening", "regenerate"}:
        wrapped = "```json\n" + wrapped + "\n```"
    with loopback(wrapped, OPTIONS) as (gen, calls):
        if entry == "opening":
            result = CharacterCreator(gen, language="zh").generate_opening_story(
                {}, "于谦", "城楼", stream_callback=chunks.append
            )
        elif entry == "continuation":
            result = StoryService(gen).generate_story_continuation(
                ORIGINAL, "登楼", {}, stream_callback=chunks.append
            )
        elif entry == "regenerate":
            result = gen.regenerate_story(DAILY, {}, "", stream_callback=chunks.append)
        elif entry == "rewrite":
            result = gen.rewrite_story_segment(
                ORIGINAL,
                ORIGINAL,
                "改写",
                {},
                "",
                player_state=DAILY,
                stream_callback=chunks.append,
            )
        else:
            args: dict[str, Any] = dict(
                player_state=DAILY if entry == "daily" else {"week": 0},
                language="zh",
                stream_callback=chunks.append,
                character_settings={},
            )
            event = (
                gen.generate_event(**args)
                if entry == "event"
                else gen.generate_round_event(**args, round_number=0, round_context="")
            )
            result = event.event_description
        assert result == REWRITE
        assert "".join(chunks) == REWRITE
        assert len(calls) == (2 if entry in {"daily", "weekly", "event"} else 1)


@pytest.mark.parametrize("review", [REVIEW, json.dumps(REVIEW)])
def test_truncated_opening_never_appends_a_review_to_the_visible_prefix(
    monkeypatch: pytest.MonkeyPatch,
    review: str,
) -> None:
    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    chunks: list[str] = []
    with loopback(("于谦登上城楼。", "length"), review, review, review) as (gen, calls):
        with pytest.raises((ValueError, RuntimeError)):
            CharacterCreator(gen, language="zh").generate_opening_story(
                {}, "于谦", "城楼", stream_callback=chunks.append
            )
        assert len(calls) >= 2
        assert "".join(chunks) == "于谦登上城楼。"


def test_legacy_decision_result_does_not_publish_protocol_data() -> None:
    with loopback(REVIEW) as (gen, calls):
        result = process_decision(
            PlayerState.model_validate({"player_name": "于谦"}),
            ORIGINAL,
            0,
            json.loads(OPTIONS)["options"],
            language="zh",
            ai_generator=gen,
        )
        assert len(calls) == 1
        assert result["result_text"] and "should_retry" not in result["result_text"]


def test_raw_opening_stream_cannot_replay_a_review() -> None:
    with loopback(REVIEW) as (gen, calls):
        stream = CharacterCreator(gen, language="zh").generate_opening_story({}, "于谦", "城楼")
        with pytest.raises(ValueError):
            next(iter(stream))
        assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        "{“issues”：[]，“should_retry”：false}",
        '{"options":[]}',
        '[{"text":"继续","effects":{}}]',
        '{"event_description":null}',
        "{}",
        "[]",
        " \t\n",
        "“”",
        "```json\n{}\n```",
        '{"event_description":"first","event_description":"second"}',
        r'{"story":"one","st\u006fry":"two"}',
        '{"event_description":"short text"',
        '{"issues":[],"should_retry":fal',
        '[{"issues":[]}',
        '{“issues”：[]，“should_retry”：false',
        "```json\n" + REVIEW,
        REVIEW + "\n" + OPTIONS,
        REVIEW + '{"event_description":"new text"}',
        "```json\n" + REVIEW + "\n```\n```json\n" + OPTIONS + "\n```",
        json.dumps({"event_description": REVIEW[:-1]}),
        REVIEW + "\n{}",
        REVIEW + "\n[]",
        REVIEW + '[{"unused":0}]',
        REVIEW + '\n```json\n{}\n```',
        '```json\n' + REVIEW + '\n```\n' + OPTIONS,
        REVIEW + '\n```json\n' + REVIEW + '\n```',
        '{"issues"',
        '{"story":"only"}\n{"issues"',
        '{"issues":[],"should_retry":false}。',
        '{"event_description":"title"}\n{"story_text":"one","story_text":"two"}',
    ],
)
def test_non_story_reply_is_not_sent_to_the_options_model(tmp_path: Path, body: str) -> None:
    chunks: list[str] = []
    with loopback(body, OPTIONS) as (gen, calls):
        gen.cache = EventCache(tmp_path)
        with pytest.raises(ValueError):
            gen.generate_event({"week": 0}, "zh", retry_count=1, stream_callback=chunks.append)
        assert not chunks and len(calls) == 1
        assert not gen.cache.get({"week": 0}, "zh")


@pytest.mark.parametrize(
    "body",
    [
        "〔日记〕今天，我把铜钥匙放进信封，交给守卫。",
        '[{"issues":[]}] was written in his notebook.',
        '“{” 是信中的第一个符号。',
        '[“他来了。”] 他看了看纸上的标记。',
        '她在信上写着 {"story":"等待"}。他追了出去。',
        'He repeated the words "story" and "story".',
        '```json\n{"issues":[]}\n```\nShe turned the page.',
        '```json\n{"story":"旧纸"}\n```\n她把纸条收进了衣袋。',
        '{"story":"first"} {"story":"second"} were the two faded notes.',
        '{"issues":[]}\n[“他来了。”] 她打开门。',
        '"{" and "}" are the two marks. He looked up.',
        '{"issues":[]}\nShe read the note and turned the key.',
        "{城门外} 他在雨里等了一夜。",
        '{“城门外”} 他在雨里等了一夜。',
        '{"The gate"} She waited in the rain.',
        '“她手里有钥匙。”她回答。',
        '["Open the gate."] She looked at the sign.',
        "[“他醒了。”] 门外的风雪停了。",
        "“钥匙在我这里。”",
        '{"issues":[]} was written on the page. She closed her diary.',
        'She wrote {"issues":[]} on the page, then turned the key.',
        '"She turned the key."',
        "```\nA winter diary\n```\nShe closed the door.",
    ],
)
def test_ordinary_prose_is_not_reparsed_as_a_model_message(body: str) -> None:
    chunks: list[str] = []
    with loopback(body) as (gen, calls):
        result = CharacterCreator(gen, language="en").generate_opening_story(
            {}, "Anne", "", stream_callback=chunks.append
        )
        assert result == body == "".join(chunks)
        assert len(calls) == 1


def test_normalized_protocol_is_not_admitted_to_or_replayed_from_event_cache(
    tmp_path: Path,
) -> None:
    event = GameEvent(
        event_description="{“issues”：[]，“should_retry”：false}", **json.loads(OPTIONS)
    )
    state = {"week": 3}
    cache = EventCache(tmp_path)
    cache.set(state, "zh", event)
    assert not cache.cache_file.exists()
    old = {cache._generate_cache_key(state, "zh"): event.model_dump()}
    cache.cache_file.write_text(json.dumps(old), encoding="utf-8")
    assert EventCache(tmp_path).get(state, "zh") is None


@pytest.mark.parametrize("stale", [True, False])
async def test_opening_sse_does_not_cache_or_replay_review_payloads(
    monkeypatch: pytest.MonkeyPatch,
    stale: bool,
) -> None:
    import time

    from config.settings import settings
    from src.api.routers import character
    from src.api.schemas import OpeningStoryRequest

    req = OpeningStoryRequest(
        player_name="于谦", language="zh", life_vision="查验粮道", character_settings={}
    )
    key = character._build_opening_story_cache_key(req)
    if stale:
        with character._cache_lock:
            character._opening_story_cache[key] = dict(
                timestamp=time.time(), generating=False, result=REVIEW
            )
    try:
        with loopback(ORIGINAL if stale else REVIEW) as (gen, calls):
            monkeypatch.setattr(
                settings, "OPENAI_BASE_URL", str(gen.ai_client.require_openai_client().base_url)
            )
            monkeypatch.setattr(settings, "OPENAI_API_KEY", "local-only")
            monkeypatch.setattr(settings, "CACHE_EVENTS", False)
            response = await character.generate_opening_story(req)
            frames = [str(item) async for item in response.body_iterator]
            assert len(calls) == 1
            assert all("should_retry" not in item for item in frames)
            with character._cache_lock:
                assert character._opening_story_cache[key]["result"] == (
                    ORIGINAL if stale else None
                )
            assert frames[-1].startswith("event: complete" if stale else "event: error")
    finally:
        with character._cache_lock:
            character._opening_story_cache.pop(key, None)


def test_legacy_regeneration_never_returns_the_error_message_as_prose() -> None:
    chunks: list[str] = []
    with loopback(REVIEW) as (gen, calls):
        with pytest.raises(StoryRewriteFailure):
            gen.regenerate_story({"week": 0}, {}, "", stream_callback=chunks.append)
        assert not chunks and len(calls) == 1


@pytest.mark.parametrize(
    "review", ['{"issues":[],"should_retry":false}', "{“issues”：[]，“should_retry”：false}"]
)
def test_prefetch_worker_cannot_mark_protocol_data_ready(review: str) -> None:
    from src.services.daily_recommended_prefetch import _validate_prefetch_event_date

    state = PlayerState.model_validate({"player_name": "于谦", **DAILY})
    event = GameEvent(
        event_description=review, story_date=TIMELINE["current_date"], **json.loads(OPTIONS)
    )
    with pytest.raises(RuntimeError):
        _validate_prefetch_event_date(state, event)


@pytest.mark.parametrize("daily", [False, True])
def test_scheduled_event_sends_only_checked_prose_not_the_options_document(daily: bool) -> None:
    from src.game.round.event_generator import RoundEventGenerator

    chunks: list[str] = []
    state = PlayerState.model_validate({"player_name": "于谦", **(DAILY if daily else {})})
    bad = json.dumps(dict(event_description=REVIEW, **json.loads(OPTIONS)))
    good = json.dumps(dict(event_description=ORIGINAL, **json.loads(OPTIONS)))
    with loopback(bad, good) as (gen, calls):
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
        event = engine._generate_scheduled_event(
            [{"description": "登楼", "parties": []}], state, stream_callback=chunks.append
        )
        assert event and event.event_description == ORIGINAL
        assert len(calls) == 2
        assert chunks == [ORIGINAL]


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_valid_day_never_spends_an_extra_request(quality: str, language: str) -> None:
    chunks: list[str] = []
    story = (
        ORIGINAL if language == "zh" else "Mara turned the key. Rain fell on the old stone steps."
    )
    with loopback(story, OPTIONS, quality=quality) as (gen, calls):
        event = gen.generate_round_event(
            player_state=DAILY,
            language=language,
            round_number=0,
            round_context="",
            character_settings={},
            stream_callback=chunks.append,
        )
        assert event.event_description == story
        assert chunks == [story]
        assert len(calls) == 2


def test_empty_fenced_protocol_is_not_an_opening() -> None:
    with loopback("```json\n ```") as (gen, calls):
        chunks: list[str] = []
        with pytest.raises(ValueError):
            CharacterCreator(gen).generate_opening_story(
                {}, "于谦", "登楼", stream_callback=chunks.append
            )
        assert not chunks and len(calls) == 1


def test_local_punctuation_edit_is_not_an_empty_chapter() -> None:
    chunks: list[str] = []
    source = "他问道：“城门开了吗？”士兵站了起来。"
    with loopback("<replacement>！</replacement>") as (gen, calls):
        result = gen.rewrite_story_segment(
            source, "？", "改用感叹号", {}, "", player_state=DAILY, stream_callback=chunks.append
        )
        assert result == source.replace("？", "！")
        assert chunks == [result] and len(calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        json.dumps({"event_description": json.dumps(REVIEW)}),
        json.dumps({"story": REVIEW}),
        json.dumps({"event_description": {}, "story_text": REVIEW}),
        '[{"text":"计分","effects":{"mood":2}}]',
    ],
)
def test_nested_response_cannot_smuggle_a_review_into_prose(bad: str) -> None:
    chunks: list[str] = []
    with loopback(bad, OPTIONS) as (gen, calls):
        with pytest.raises(ValueError):
            gen.generate_event(DAILY, "zh", retry_count=1, stream_callback=chunks.append)
        assert len(calls) == 1 and not chunks


def test_raw_opening_unwrap_does_not_hide_a_length_stop() -> None:
    wrapped = json.dumps({"opening_story": ORIGINAL})
    with loopback((wrapped, "length")) as (gen, calls):
        stream = CharacterCreator(gen).generate_opening_story({}, "于谦", "登楼")
        with pytest.raises((RuntimeError, ValueError)):
            next(iter(stream))
        assert len(calls) == 1


def test_first_day_judge_still_accepts_its_own_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    settings = {"name": "于谦", "era": {"year": 1421, "era_description": "明朝"}}
    day = dict(
        DAILY,
        timeline=build_daily_timeline(start_date="1421-04-10", day_index=0),
        character_settings=settings,
        player_name="于谦",
    )
    story = "于谦登上城楼，低头望着雨水浸湿的石阶。城外的马蹄声越来越近。\n\n他收好旧日的舆图，走向等候的守卫。"
    chunks: list[str] = []
    with loopback(json.dumps({"event_description": story}), REVIEW, OPTIONS) as (gen, calls):
        event = gen.generate_round_event(
            day, "zh", 0, "", character_settings=settings, stream_callback=chunks.append
        )
        assert event.event_description == story and event.delivery_notice is None
        assert chunks == [story] and len(calls) == 3


@pytest.mark.parametrize("raw", [
    '{"opening_story":“城外，风声渐紧：是她。”}',
    '{“opening_story”：“城外，风声渐紧：是她。”}',
    '{"opening_story":"城外，风声渐紧：是她。"}',
])
def test_opening_can_recover_normalized_field_without_changing_prose(raw: str) -> None:
    chunks: list[str] = []
    with loopback(raw) as (gen, calls):
        result = CharacterCreator(gen, language="zh").generate_opening_story(
            {}, "于谦", "城楼", stream_callback=chunks.append
        )
        assert result == "城外，风声渐紧：是她。" == "".join(chunks)
        assert len(calls) == 1


@pytest.mark.parametrize(
    "reply",
    [
        REVIEW,
        json.dumps(REVIEW),
        json.dumps({"event_description": ORIGINAL}, ensure_ascii=False),
        '[{"text":"开门","effects":{"mood":1}}]',
        '{“issues”：[]，“should_retry”：false}',
        "```json\n" + REVIEW + "\n```",
    ],
)
def test_interrupted_structured_reply_cannot_be_mistaken_for_a_short_chapter(reply: str) -> None:
    from src.ai.narrative_body import is_plain_narrative, narrative_body

    for length in range(reply.index("{") + 1, len(reply)):
        partial = reply[:length]
        assert not narrative_body(partial), length
        assert not is_plain_narrative(partial)
        assert not narrative_body(partial, "story_continuation", fragment=True)


@pytest.mark.parametrize("raw", ['{"iss', '{"event_descr', json.dumps(REVIEW)[:-1]])
def test_cut_protocol_is_not_a_completed_opening(raw: str) -> None:
    chunks: list[str] = []
    with loopback(raw) as (gen, calls), pytest.raises(ValueError):
        CharacterCreator(gen).generate_opening_story(
            {}, "于谦", "城楼", stream_callback=chunks.append
        )
    assert not chunks and len(calls) == 1


@pytest.mark.parametrize("raw", [
    "``` json\n" + OPTIONS + "\n```",
    "```\tJSON\n" + REVIEW + "\n```",
    json.dumps([OPTIONS]),
    json.dumps([REVIEW[:-1]]),
    json.dumps([OPTIONS])[:-2],
    json.dumps(json.dumps(REVIEW)),
    json.dumps([json.dumps([OPTIONS])]),
    "~~~ json\n" + OPTIONS + "\n~~~",
    "~~~~JSON\n" + REVIEW + "\n~~~~",
    "~~~json\n" + OPTIONS[:-1],
    '["开门", "等待",]',
    '["Open", "Wait", ]',
    '[“开门”，“等待”，]',
    '[ "Open", "Wait",',
    '["Open", "Wait",, "Stay"]',
    '["开门", "等待" "离开"]',
    '["开门" "等待"]',
    '["Open" "Wait", "Return"]',
    '[“开门” “等待” “离开”]',
    '["Open", "Wait" "Return"]' + REVIEW,
    '["Open", "Wait", ]' + REVIEW,
    json.dumps(REVIEW) + "\n" + OPTIONS,
    json.dumps(json.dumps(REVIEW)) + "\n" + json.dumps(OPTIONS),
    json.dumps(REVIEW) + "\n" + '{"options":',
    '["开门", "等一',
    '["Open the gate", "Wait"',
    '[“开门”，“等一',
])
def test_document_wrappers_never_turn_options_into_dialogue(raw: str, tmp_path: Path) -> None:
    from src.ai.narrative_body import MissingNarrativeBody, narrative_body, opening_stream

    assert not narrative_body(raw)
    assert not narrative_body(raw, "story_continuation", fragment=True)
    with pytest.raises(MissingNarrativeBody):
        next(opening_stream(iter((raw[:8], raw[8:]))))
    cache = EventCache(tmp_path)
    cache.set(DAILY, "zh", GameEvent(event_description=raw, **json.loads(OPTIONS)))
    assert not cache.cache_file.exists()


@pytest.mark.parametrize("text", [
    '[“城门开了。”]',
    '["She turned the key."]',
    '"Go." "Wait."',
    json.dumps(REVIEW) + "\nShe folded the note.",
    '["旧站", "新站",] 两个名称已经褪了色。',
    '["旧站" "新站"] 两个名称已经褪了色。',
    json.dumps(REVIEW) + '\n"Go."',
    json.dumps(REVIEW) + '\n"回家吧。"',
    json.dumps(REVIEW) + '\n"Go." "Wait."',
    json.dumps(json.dumps(REVIEW)) + '\n"Go."',
    json.dumps(REVIEW) + '\n"She said, \\"Go.\\""',
    '"[Go!]" Then there was silence.',
    '``` json\n{"story":"旧纸"}\n```\n她把纸条收进了衣袋。',
    '```\tjson\n{"issues":[]}\n```\nShe turned the page.',
    '``` python\nprint("hello")\n```',
    '~ 她循着雨声，推开了门。',
    '~~~ 北门旧事 ~~~\n他在城门边等了一夜。',
    '~~~ json\n{"story":"Wait"}\n~~~\nShe closed the notebook.',
    '["旧站", "新站" 字样的路牌] 她停下脚步。',
])
def test_document_wrappers_preserve_dialogue_and_code_in_prose(text: str) -> None:
    from src.ai.narrative_body import narrative_body, opening_stream

    assert narrative_body(text) == text
    assert "".join(opening_stream(iter((text[:1], text[1:])))) == text


@pytest.mark.parametrize("reply", ["？”", '{"story_continuation":"？”"}', '{"story":"？”"}'])
def test_truncated_question_can_end_with_only_punctuation(
    reply: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.ai.narrative_body import narrative_body

    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    prefix = "他问：“你是谁"
    chunks: list[str] = []
    with loopback((prefix, "length"), reply) as (gen, calls):
        result = CharacterCreator(gen, language="zh").generate_opening_story(
            {}, "于谦", "城楼", stream_callback=chunks.append,
        )
        assert result == "".join(chunks) == prefix + "？”"
        assert len(calls) == 2
    assert not narrative_body(reply)


def test_document_wrappers_recover_only_the_single_body() -> None:
    from src.ai.narrative_body import narrative_body, opening_stream

    for complete in (
        '``` json\n{"story":"晨光照进门槛。"}\n```',
        '~~~\tjson\n{"story":"晨光照进门槛。"}\n~~~~',
        json.dumps(['{"story":"晨光照进门槛。"}']),
    ):
        assert narrative_body(complete) == "晨光照进门槛。"
        assert list(opening_stream(iter(complete))) == ["晨光照进门槛。"]


@pytest.mark.parametrize("language,draft,clean", [
    ("zh", "你收起笔。医生说 the treatment was risk-free。你轻轻点头。",
     "你收起笔。医生拿起病历，说明还需要观察。你轻轻点头。"),
    ("en", "You sat down. The doctor said 手术零风险. You waited.",
     "You sat down. The doctor discussed the possible complications. You waited."),
])
@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("with_world", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
def test_regeneration_checks_the_actual_last_draft_before_any_callback(
    language, draft, clean, with_world, recovered, daily,
):
    from src.game.world_model import WorldModel
    from tests.story_round_transport import round_settings

    chunks = []
    revision = clean if recovered else draft
    world = WorldModel() if with_world else None
    with round_settings(), loopback(draft, revision, REVIEW) as (gen, calls):
        def regenerate():
            return gen.regenerate_story(
                DAILY if daily else {"week": 0}, {}, "", language=language, stream_callback=chunks.append,
                world_model=world,
            )

        from src.ai.professional_risk import find_unsafe_professional_claims

        result = regenerate()
        assert chunks == [result] and not find_unsafe_professional_claims(result)
        if recovered:
            assert result == clean
        else:
            assert ("〔已隐去〕" if language == "zh" else "(redacted)") in result
            assert ("有资质的医疗专业人士" if language == "zh" else "qualified medical professional") in result
        assert len(calls) == 2 + int(with_world)


def _location_conflict():
    return json.dumps({"should_retry": True, "issues": [{
        "dimension": "geographic", "severity": "CRITICAL", "description": "Different location",
        "evidence": "Geographic discontinuity", "fix_suggestion": "Show how the train arrived",
    }]})


@pytest.mark.parametrize("language,source,warning", [
    ("zh", "你把书放进布袋。医生强调，不能承诺治疗 risk-free。你记下了日期。", "不能承诺治疗 〔已隐去〕"),
    ("en", "You sat down. The doctor did not promise 手术零风险. You waited.",
     "did not promise 手术(redacted)"),
])
def test_recheck_preserves_the_denial_after_a_late_consistency_edit(language, source, warning):
    from src.ai.professional_risk import find_unsafe_professional_claims
    from src.game.world_model import WorldModel
    from tests.story_round_transport import round_settings

    conflict = _location_conflict()
    draft = "你坐在车窗边。列车已经抵达终点。" if language == "zh" else "You sat by the window. The train arrived."
    chunks = []
    with round_settings(), loopback(draft, conflict, source, REVIEW) as (gen, calls):
        result = gen.regenerate_story(
            {"week": 1}, {}, "", language=language, world_model=WorldModel(),
            stream_callback=chunks.append,
        )
    assert len(calls) == 4 and chunks == [result]
    assert warning in result and not find_unsafe_professional_claims(result)


@pytest.mark.parametrize("state", [DAILY, {"week": 0}])
def test_regeneration_never_publishes_a_claim_that_is_still_unsafe_after_the_edit(state):
    from tests.story_round_transport import round_settings

    draft = "You sat down. The doctor said the surgery was 零风险；无风险。"
    chunks = []
    with round_settings(), loopback(draft, draft) as (gen, calls):
        with pytest.raises(StoryRewriteFailure):
            gen.regenerate_story(state, {}, "", language="en", stream_callback=chunks.append)
    assert len(calls) == 2 and not chunks


@pytest.mark.parametrize("phase", ["delivery", "retry"])
def test_weekly_regeneration_preserves_legacy_callback_failure_handling(phase):
    from tests.story_round_transport import round_settings

    source = ORIGINAL if phase == "delivery" else "医生说手术零风险。"
    received = []

    def caller(value):
        received.append(value)
        raise StoryRewriteFailure("private callback message")

    with round_settings(), loopback(source) as (gen, calls):
        result = gen.regenerate_story(
            {"week": 0}, {}, "", language="zh",
            stream_callback=caller if phase == "delivery" else None,
            status_callback=caller if phase == "retry" else None,
        )
    assert result == "生成故事失败，请重试。" and len(calls) == 1
    assert received == [source if phase == "delivery" else "retry"]


@pytest.mark.parametrize("language,phrase,unit,notice", [
    ("zh", "医生说手术零风险，还说治疗 risk-free。她拿起病历，走向门外。",
     "她在大厅里等着。", "有资质的医疗专业人士"),
    ("en", "The doctor said surgery was risk-free and promised 治疗零风险. She left.",
     "She sat in the hall. ", "qualified medical professional"),
])
@pytest.mark.parametrize("near_limit", [False, True])
def test_regeneration_corrects_both_languages_once_before_review(
    language, phrase, unit, notice, near_limit,
):
    from src.ai.budgets import measure_narrative_length
    from src.ai.professional_risk import guard_display_claims
    from src.game.world_model import WorldModel
    from tests.story_round_transport import round_settings

    text = phrase
    limit = 1400 if language == "zh" else 900
    if near_limit:
        short = guard_display_claims(phrase, language)
        assert short is not None
        room = limit - measure_narrative_length(short, language)
        text = unit * (room // measure_narrative_length(unit, language)) + phrase
    expected = guard_display_claims(text, language)
    assert expected and expected.count(notice) == 1
    if near_limit:
        assert 0 <= limit - measure_narrative_length(expected, language) < 12
    chunks = []
    with round_settings(), loopback(text, text, REVIEW) as (gen, calls):
        output = gen.regenerate_story(
            DAILY, {}, "", language=language, world_model=WorldModel(), stream_callback=chunks.append,
        )
    assert output == expected and chunks == [expected] and len(calls) == 3
    assert expected in calls[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("language,source,notice", [
    ("zh", "医生说手术零风险，还说治疗 risk-free。她拿起病历，走向门外。",
     "有资质的医疗专业人士"),
    ("en", "The doctor said surgery was risk-free and promised 治疗零风险. She left.",
     "qualified medical professional"),
    ("zh", "医生说：“手术并非零风险，也不能说治疗 risk-free。”她走出门。", "有资质的医疗专业人士"),
    ("en", "The doctor said, “It is not risk-free, and I never promised 手术零风险.” She left.",
     "qualified medical professional"),
])
def test_weekly_consistency_review_sees_the_same_bilingual_edit_as_the_callback(
    language, source, notice,
):
    from src.ai.professional_risk import find_unsafe_professional_claims
    from src.game.world_model import WorldModel
    from tests.story_round_transport import round_settings

    conflict = _location_conflict()
    draft = "她在车上看书。列车已经抵达终点。" if language == "zh" else "She sat on the train. It stopped."
    chunks = []
    with round_settings(), loopback(draft, conflict, source, REVIEW) as (gen, calls):
        story = gen.regenerate_story(
            {"week": 1}, {}, "", language=language, stream_callback=chunks.append,
            world_model=WorldModel(),
        )
    assert len(calls) == 4 and chunks == [story]
    assert story.count(notice) == 1 and not find_unsafe_professional_claims(story)
    assert story in calls[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("state", [DAILY, {"week": 1}])
@pytest.mark.parametrize("quality", ["expert", "master"])
def test_unsafe_late_revision_never_becomes_a_success_placeholder(state, quality):
    from src.game.world_model import WorldModel
    from tests.story_round_transport import round_settings

    draft = "She sat on the train. It stopped."
    unsafe = "You sat down. The doctor said the surgery was 零风险；无风险。"
    chunks = []
    with round_settings(), loopback(draft, _location_conflict(), unsafe, REVIEW, quality=quality) as (gen, calls):
        with pytest.raises(StoryRewriteFailure):
            gen.regenerate_story(
                state, {}, "", language="en", world_model=WorldModel(),
                stream_callback=chunks.append,
            )
    assert len(calls) == 3 and not chunks


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("size", [500, 501, 880])
@pytest.mark.parametrize("restart", ["draft", "paragraph"])
def test_long_prose_replay_recovers_once_in_the_reader(
    language: str, size: int, restart: str,
) -> None:
    zh = language == "zh"
    intro = "院里落了雨。\n\n" if zh else "It was raining.\n\n"
    lead = "她翻开信封，" if zh else "She opened the letter. "
    trail = "她把笔放到窗台" if zh else "She put down the pen"
    middle = ("纸上写着旧日的见闻。" if zh else "The years went by. ") * 100
    end = "，抬眼看他。" if zh else " and looked up."
    body = middle[:size - len(lead) - len(trail) - 2]
    paragraph = lead + body.rstrip().ljust(len(body), ".") + "\n\n" + trail
    assert len(paragraph) == size
    first = paragraph if restart == "draft" else intro + paragraph
    chunks: list[str] = []
    with loopback((first, "length"), paragraph + end, OPTIONS, quality="master") as (gen, calls):
        event = gen.generate_round_event(
            player_state=DAILY, language=language, round_number=0, round_context="",
            character_settings={}, stream_callback=chunks.append,
        )
    assert event.event_description == "".join(chunks) == first + end
    assert len(calls) == 3
    assert calls[-1]["messages"][-1]["content"].count(lead) == 1


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("finish", ["stop", "length"])
def test_echo_at_the_full_prompt_window_cannot_finish_a_cut_on_its_own(
    language: str, finish: str,
) -> None:
    from src.ai.budgets import GenerationCallTracker, resolve_narrative_budget
    from src.ai.truncation_recovery import PROSE_EXCERPT_CHARS

    zh = language == "zh"
    hidden = "旧页另存。\n\n" if zh else "The earlier page.\n\n"
    lead = "灯火微明。" if zh else "The room was quiet. "
    echo = "他提起那盏灯" if zh else "She held the lamp"
    ending = "走出屋子。" if zh else " and went outside."
    history = ("无人应答。" if zh else "No answer. ") * (PROSE_EXCERPT_CHARS // 4)
    separator = "。\n\n" if zh else ".\n\n"
    excerpt = lead + history[:PROSE_EXCERPT_CHARS - len(lead) - len(separator)] + separator
    first = hidden + excerpt + echo
    tracker = GenerationCallTracker(resolve_narrative_budget("round", "generate", "expert", language))
    with loopback((first, "length"), (excerpt + echo, finish), echo + ending) as (gen, calls):
        result = gen.story_gen._call_required_round_story(
            language=language, system_prompt="Writer", user_prompt="Story", generation_tracker=tracker,
        )
    assert len(calls) == tracker.prose_calls == 3
    prompt = calls[1]["messages"][-1]["content"]
    assert hidden not in prompt and excerpt in prompt and prompt.endswith(echo)
    assert result == first + ending


@pytest.mark.parametrize(
    "first, more, language",
    [
        ("No. ", "No. That could not be true.", "en"),
        ("雨。", "雨。四野都是雨。", "zh"),
        ("He set the letters on the old ", "old desk and sat down.", "en"),
        ("她写了又写，写到第17", "17号信箱的地址。", "zh"),
    ],
)
def test_continuation_keeps_intentional_short_repetitions(
    first: str, more: str, language: str,
) -> None:
    with loopback((first, "length"), more, OPTIONS) as (gen, calls):
        event = gen.generate_round_event(
            player_state=DAILY, language=language, round_number=0, round_context="",
            character_settings={},
        )
    assert event.event_description == first + more
    assert len(calls) == 3


@pytest.mark.parametrize(
    "language, dialogue, ending",
    [
        ("zh", "一，二，", "孩子跟着这四拍，慢慢走过了桥。"),
        ("en", "One, two, ", "the four steady beats echoed through the room."),
        ("zh", "走！快走！", "他把这句口令喊了两遍。"),
        ("en", "Run! Run! ", "she yelled four times before they left."),
        ("zh", "走过桥，走过街。\n", "他们唱了两遍。"),
        ("en", "Rain on the roof, rain on the stone.\n", "The choir repeated the verse."),
        ("zh", "“有人在吗？”", "他连问两遍，屋内仍然一片寂静。"),
        ("zh", "“还记得那天吗？你说呢？”", "两封信的开头竟然一模一样。"),
        ("en", "“Can you still hear me?” ", "She asked twice."),
        ("en", "Where have the old men gone?\n\n", "The chorus repeated the line."),
    ],
)
def test_a_repeated_line_is_not_an_echo_when_none_was_requested(
    language: str, dialogue: str, ending: str,
) -> None:
    chunks: list[str] = []
    with loopback((dialogue, "length"), dialogue + ending, OPTIONS) as (gen, calls):
        event = gen.generate_round_event(
            player_state=DAILY, language=language, round_number=0, round_context="",
            character_settings={}, stream_callback=chunks.append,
        )
    assert event.event_description == "".join(chunks) == dialogue + dialogue + ending
    assert len(calls) == 3
