"""Count the actual requests accepted on loopback, including retries inside the SDK."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import openai
import pytest

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import ModelEventCollector
from src.ai.budgets import (
    CallCategory,
    GenerationBudgetExceeded,
    GenerationCallTracker,
    GenerationDeadlineExceeded,
    resolve_narrative_budget,
)
from src.ai.client import AIClient
from src.ai.consistency_validator import ConsistencyValidator
from src.game.world_model import WorldModel
from src.observability.request_context import bind_current_context

pytestmark = pytest.mark.integration


@dataclass
class Reply:
    status: int = 200
    text: str = "finished."
    finish: str = "stop"
    retry_ms: int = 1
    code: str | None = None
    pause: float = 0.0
    delay_headers: float = 0.0
    should_retry: str | None = None
    location: str = "/v1/chat/completions"
    usage: Any = None
    error_content_type: str = "application/json"
    raw_error: str | None = None
    raw_response: str | None = None


@dataclass
class Endpoint:
    client: AIClient
    replies: list[Reply]
    requests: list[dict[str, Any]]
    events: list[dict[str, Any]]


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    replies: list[Reply] = []
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(
                dict(
                    body,
                    path=self.path,
                    authenticated=self.headers.get("Authorization") == "Bearer test-only",
                    sdk_retry=int(self.headers.get("x-stainless-retry-count", "0")),
                    received=time.monotonic(),
                    read_timeout=self.headers.get("x-stainless-read-timeout"),
                )
            )
            reply = replies.pop(0) if replies else Reply(400, "unexpected request")
            if not reply.status:
                self.close_connection = True
                return
            if reply.delay_headers:
                time.sleep(reply.delay_headers)
            self.send_response(reply.status)
            if reply.should_retry is not None:
                self.send_header("x-should-retry", reply.should_retry)
            if reply.status == 307:
                self.send_header("Location", reply.location)
            if reply.status != 200:
                self.send_header("retry-after-ms", str(reply.retry_ms))
                self.send_header("Content-Type", reply.error_content_type)
                payload = reply.raw_error or json.dumps({
                    "error": {"message": reply.text, "code": reply.code},
                    "usage": reply.usage,
                })
            elif reply.raw_response is not None:
                self.send_header("Content-Type", reply.error_content_type)
                payload = reply.raw_response
            else:
                stream = body.get("stream")
                choice = {
                    "index": 0,
                    "finish_reason": reply.finish,
                    "delta" if stream else "message": {"role": "assistant", "content": reply.text},
                }
                payload = json.dumps(
                    {
                        "id": "local",
                        "model": body["model"],
                        "created": 1,
                        "choices": [choice],
                        "usage": reply.usage,
                        "object": "chat.completion.chunk" if stream else "chat.completion",
                    }
                )
                if stream:
                    self.send_header("Content-Type", "text/event-stream")
                    payload = f"data: {payload}\n\ndata: [DONE]\n\n"
                else:
                    self.send_header("Content-Type", "application/json")
            self.end_headers()
            if reply.pause:
                for _ in range(8):
                    time.sleep(reply.pause)
                    try:
                        self.wfile.write(b": heartbeat\n\n")
                    except (ConnectionResetError, BrokenPipeError):
                        return
            self.wfile.write(payload.encode())

    logger = logging.getLogger("model")
    previous = logger.level
    collector = ModelEventCollector()
    logger.addHandler(collector)
    logger.setLevel(logging.INFO)
    set_feature("model_fallback", False)
    set_feature("truncation_recovery", True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        client = AIClient(
            api_key="test-only",
            model="deepseek-v4-flash",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
        )
        try:
            # Resolve SDK lazy imports before a test starts a sub-second timer.
            # This never sends a request, even when only one test is selected.
            _ = client.require_openai_client().chat.completions
            yield Endpoint(client, replies, requests, collector.events)
        finally:
            client.require_openai_client().close()
            server.shutdown()
            worker.join()
            logger.removeHandler(collector)
            logger.setLevel(previous)
            collector.close()
            reset_features()


def tracker_for(quality: str = "expert", **limits: Any) -> GenerationCallTracker:
    budget = resolve_narrative_budget("round", "generate", quality, "en")
    return GenerationCallTracker(replace(budget, **limits))


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("success_reports", [True, False])
def test_retry_counts_only_usage_reported_by_each_request(
    endpoint: Endpoint, streamed: bool, success_reports: bool
) -> None:
    from src.observability.story_delivery import delivery_scope

    failed = {
        "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
        "prompt_cache_hit_tokens": 3, "prompt_cache_miss_tokens": 7,
    }
    succeeded = {
        "prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 7,
        "prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 4,
    }
    private = "not-for-telemetry"
    endpoint.replies.extend([
        Reply(429, private, usage={**failed, "comment": private}),
        Reply(usage=succeeded if success_reports else None),
    ])
    tracker = tracker_for()
    with delivery_scope(None, "opening", language="zh") as delivery:
        assert endpoint.client.call(
            "system", "user", generation_tracker=tracker,
            stream_callback=[].append if streamed else None,
        ) == "finished."
        delivery.finish("delivered")
    assert len(endpoint.requests) == tracker.total_calls == delivery.counts.calls == 2
    assert [r["token_usage"] for r in endpoint.events] == [failed, succeeded if success_reports else None]
    assert private not in json.dumps(endpoint.events)
    assert delivery.counts.usage_calls == (2 if success_reports else 1)
    assert delivery.counts.known_tokens == (19 if success_reports else 12)
    assert delivery.counts.uncached_prompt_tokens == (11 if success_reports else None)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("usage,expected", [
    ({"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 0}, None),
    ({"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 12}, None),
    ({"completion_tokens": 3, "total_tokens": 2}, None),
    ({"prompt_cache_hit_tokens": 8, "total_tokens": 0}, None),
    ({"prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 6,
      "completion_tokens": 3, "total_tokens": 10}, None),
    ({"prompt_cache_miss_tokens": 2, "total_tokens": 11}, 11),
    ({"prompt_tokens": 8, "completion_tokens": 3}, None),
    ({"total_tokens": -1}, None),
    ({"total_tokens": True}, None),
    ({"total_tokens": 1.5}, None),
    ({"total_tokens": float("nan")}, None),
    ({"total_tokens": float("inf")}, None),
    ({"total_tokens": "11"}, None),
    ({"total_tokens": 0}, 0),
    ({"total_tokens": 11}, 11),
])
def test_usage_never_changes_delivery_or_invents_totals(
    endpoint: Endpoint, streamed: bool, usage: Any, expected: int | None,
) -> None:
    from src.observability.story_delivery import delivery_scope

    endpoint.replies.append(Reply(usage=usage))
    tracker = tracker_for()
    seen: list[Any] = []
    with delivery_scope(None, "opening", language="en") as delivery:
        assert endpoint.client.call(
            "system", "user", generation_tracker=tracker,
            stream_callback=[].append if streamed else None, usage_callback=seen.append,
        ) == "finished."
        delivery.finish("ready")
    event, = endpoint.events
    receipt, = seen
    assert len(endpoint.requests) == tracker.total_calls == delivery.counts.calls == 1
    assert event["outcome"] == "success" and event["total_tokens"] == receipt.total_tokens == expected
    assert (event["token_usage"] or {}).get("total_tokens") == expected
    assert delivery.counts.usage_calls == int(expected is not None)
    assert delivery.counts.known_tokens == (expected or 0)
    assert delivery.counts.uncached_prompt_tokens is None


def test_bad_usage_alone_must_not_restart_a_successful_call(endpoint: Endpoint) -> None:
    tracker = tracker_for()
    endpoint.replies.extend([
        Reply(text="First.", usage={"prompt_tokens": float("nan"), "total_tokens": 11}),
        Reply(text="Unexpected retry."),
    ])
    result = endpoint.client.call_with_retry("system", "user", generation_tracker=tracker)
    assert len(endpoint.requests) == tracker.total_calls == len(endpoint.events) == 1
    assert result == "First."
    event, = endpoint.events
    assert event["prompt_tokens"] is None and event["total_tokens"] == 11


_PRIMARY = {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}
_METERED = {**_PRIMARY, "prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 6}
_NO_OUTPUT = {key: n for key, n in _METERED.items() if key != "completion_tokens"}


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("reports,receipt", [
    *[
        ([{field: 5}, {field: 0}, {"total_tokens": 0}, *tail], None)
        for field in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
        for tail in ([], [{}])
    ],
    ([{"prompt_tokens": 17}, {"prompt_tokens": 9}, {"completion_tokens": 4, "total_tokens": 13}], None),
    ([{"prompt_tokens": 12}, {"prompt_tokens": 9}, {"completion_tokens": 4, "total_tokens": 13}, {}], None),
    ([{"completion_tokens": 4}, {"completion_tokens": 3}, {"prompt_tokens": 8, "total_tokens": 11}], None),
    ([{"prompt_cache_hit_tokens": 8}, {"prompt_cache_hit_tokens": 1}, {"completion_tokens": 3, "total_tokens": 4}], None),
    ([{"prompt_tokens": 9}, {"prompt_tokens": 17}, {"completion_tokens": 4, "total_tokens": 13}], None),
    ([{"total_tokens": 0}, {"completion_tokens": 0}, {"completion_tokens": 5}, {}], None),
    ([_METERED, {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}, {}], {"total_tokens": 11}),
    ([{"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}, _METERED], {"total_tokens": 11}),
    ([_METERED, {"prompt_cache_hit_tokens": 13}, {"prompt_cache_hit_tokens": 0}], _PRIMARY),
    ([
        {"prompt_cache_hit_tokens": 1, "prompt_cache_miss_tokens": 8},
        {"prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 1},
        {"total_tokens": 9},
    ], {"total_tokens": 9}),
    ([{"prompt_tokens": 14, "completion_tokens": 4}, _PRIMARY], None),
    ([_METERED, {}], _METERED),
    ([_METERED, None, {"total_tokens": 11}], _METERED),
    ([_METERED, {"total_tokens": 0}, {"total_tokens": 11}], None),
    ([_METERED, {**_PRIMARY, "total_tokens": 0}], None),
    ([_PRIMARY, _NO_OUTPUT], _PRIMARY),
    ([_NO_OUTPUT, _PRIMARY], _PRIMARY),
    ([
        _METERED,
        {"prompt_cache_hit_tokens": 1, "prompt_cache_miss_tokens": 7},
        {**_NO_OUTPUT, "prompt_cache_hit_tokens": 1, "prompt_cache_miss_tokens": 7},
    ], _PRIMARY),
])
def test_stream_usage_is_one_receipt_not_the_last_frame(
    endpoint: Endpoint, raw: bool, reports: list[Any], receipt: dict[str, int] | None,
) -> None:
    from src.observability.story_delivery import delivery_scope

    expected = (receipt or {}).get("total_tokens")
    choice = {"index": 0, "delta": {"content": "OK."}, "finish_reason": "stop"}
    data = [{"choices": [] if i else [choice], "usage": item} for i, item in enumerate(reports)]
    frames = "".join(f"data: {json.dumps(value)}\n\n" for value in data) + "data: [DONE]\n\n"
    endpoint.replies.append(Reply(raw_response=frames, error_content_type="text/event-stream"))
    with delivery_scope(None, "opening", language="en") as delivery:
        if raw:
            assert len(list(endpoint.client.stream("system", "user"))) == len(data)
        else:
            seen: list[Any] = []
            assert endpoint.client.call(
                "system", "user", stream_callback=[].append, usage_callback=seen.append,
            ) == "OK."
            callback, = seen
            assert callback.total_tokens == expected
        delivery.finish("ready")
    event, = endpoint.events
    assert len(endpoint.requests) == delivery.counts.calls == 1
    assert event["outcome"] == "success" and event["total_tokens"] == expected
    assert delivery.counts.usage_calls == int(expected is not None)
    assert delivery.counts.uncached_prompt_tokens == (receipt or {}).get("prompt_cache_miss_tokens")
    assert delivery.counts.cached_prompt_tokens == (receipt or {}).get("prompt_cache_hit_tokens")
    assert (event["token_usage"] or None) == receipt


@pytest.mark.parametrize("fields,expected", [
    ('"usage":{"total_tokens":7,"total_tokens":0}', None),
    ('"usage":{"total_tokens":8},"usage":{"total_tokens":0}', None),
    ('"usage":{"total_tokens":0}', 0),
])
def test_ambiguous_provider_error_usage_cannot_hide_a_charge(
    endpoint: Endpoint, fields: str, expected: int | None,
) -> None:
    raw = '{"error":{"message":"request failed"},' + fields + '}'
    endpoint.replies.append(Reply(400, raw_error=raw))
    with pytest.raises(openai.BadRequestError):
        endpoint.client.call("system", "user")
    assert len(endpoint.requests) == len(endpoint.events) == 1
    assert endpoint.events[0]["total_tokens"] == expected


@pytest.mark.parametrize("usage,expected", [
    (None, None), ({"total_tokens": 0}, 0), ({"total_tokens": 7}, 7),
    ("ignored", None), ({"total_tokens": True}, None), ({"total_tokens": -1}, None),
    ({"total_tokens": 0.5}, None), ({"total_tokens": "7"}, None),
    ({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 11}, None),
    ({"completion_tokens": 8, "total_tokens": 7}, None),
])
def test_error_usage_never_infers_tokens_from_the_error_or_corrupt_counters(
    endpoint: Endpoint, usage: Any, expected: int | None
) -> None:
    endpoint.replies.append(Reply(400, '{"usage":{"total_tokens":999}}', usage=usage))
    with pytest.raises(openai.BadRequestError):
        endpoint.client.call("system", "user")
    assert len(endpoint.events) == len(endpoint.requests) == 1
    assert endpoint.events[0]["total_tokens"] == expected
    assert "usage" not in endpoint.events[0]["error_message"]


@pytest.mark.parametrize("media,expected", [
    ("application/problem+json; charset=utf-8", 12),
    ("text/plain", None),
])
def test_error_usage_requires_structured_json(
    endpoint: Endpoint, media: str, expected: int | None
) -> None:
    endpoint.replies.append(Reply(400, usage={"total_tokens": 12}, error_content_type=media))
    with pytest.raises(openai.BadRequestError):
        endpoint.client.call("system", "user")
    assert len(endpoint.events) == len(endpoint.requests) == 1
    assert endpoint.events[0]["total_tokens"] == expected


@pytest.mark.parametrize("mode", ["sync", "callback", "raw"])
def test_sdk_retries_are_visible_and_charged_once(endpoint: Endpoint, mode: str) -> None:
    endpoint.replies.extend([Reply(503, "private error"), Reply(429), Reply()])
    client = endpoint.client
    # Check a supplied SDK instance too, independent of application defaults.
    client.client = client.require_openai_client().with_options(max_retries=5)
    tracker = tracker_for()
    tracker.consume("prose")
    chunks: list[str] = []
    if mode == "raw":
        chunks.extend(
            part.choices[0].delta.content
            for part in client.stream("system", "private prompt", generation_tracker=tracker)
        )
    else:
        result = client.call(
            "system",
            "private prompt",
            generation_tracker=tracker,
            stream_callback=chunks.append if mode == "callback" else None,
        )
        assert result == "finished."
    assert chunks == ([] if mode == "sync" else ["finished."])
    assert len(endpoint.requests) == tracker.prose_calls == len(endpoint.events) == 3
    assert [r["sdk_retry"] for r in endpoint.requests] == [0, 0, 0]
    assert [e["retry_index"] for e in endpoint.events] == [0, 1, 2]
    assert [e["http_status"] for e in endpoint.events] == [503, 429, None]
    assert [e["budget_category"] for e in endpoint.events] == ["prose"] * 3
    assert "private" not in json.dumps(endpoint.events)


@pytest.mark.parametrize("mode", ["sync", "raw"])
def test_expired_queue_does_not_wait_for_release_or_send(endpoint: Endpoint, mode: str) -> None:
    endpoint.replies.append(Reply())
    client = endpoint.client
    slot = client._semaphore = threading.Semaphore(0)
    tracker = tracker_for(total_deadline_seconds=0.12)
    tracker.consume("prose")

    def generate() -> None:
        if mode == "raw":
            list(client.stream("system", "user", generation_tracker=tracker))
        else:
            client.call("system", "user", generation_tracker=tracker)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(bind_current_context(generate))
        try:
            with pytest.raises(GenerationDeadlineExceeded):
                future.result(timeout=0.55)
        finally:
            slot.release()
    assert not endpoint.requests
    assert tracker.total_calls == 0
    assert not [e for e in endpoint.events if e["phase"] == "provider"]


def test_no_hidden_send_when_retry_after_exceeds_shared_deadline(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(503, retry_ms=250), Reply()])
    tracker = tracker_for(total_deadline_seconds=0.12)
    tracker.consume("option")
    with pytest.raises(GenerationDeadlineExceeded):
        endpoint.client.call("system", "options", generation_tracker=tracker)
    assert len(endpoint.requests) == len(endpoint.events) == tracker.option_calls == 1


@pytest.mark.parametrize("fallback", [False, True])
def test_fast_cannot_borrow_from_options_or_replay_at_another_layer(
    endpoint: Endpoint,
    fallback: bool,
) -> None:
    set_feature("model_fallback", fallback)
    endpoint.replies.extend([Reply(503), Reply(503), Reply()])
    tracker = tracker_for("fast")
    with pytest.raises(GenerationBudgetExceeded, match="prose"):
        endpoint.client.call_with_retry("system", "user", retry_count=3, generation_tracker=tracker)
    assert len(endpoint.requests) == tracker.total_calls == tracker.prose_calls == 2
    assert len(endpoint.events) == 2
    assert endpoint.requests[-1]["model"] == (
        "deepseek-v4-pro" if fallback else "deepseek-v4-flash"
    )


def test_direct_calls_must_charge_even_without_upstream_precharge(endpoint: Endpoint) -> None:
    tracker = tracker_for("fast")
    endpoint.replies.extend([Reply(), Reply(), Reply()])
    for _ in range(2):
        assert endpoint.client.call("system", "story", generation_tracker=tracker) == "finished."
    with pytest.raises(GenerationBudgetExceeded):
        endpoint.client.call("system", "story", generation_tracker=tracker)
    assert len(endpoint.events) == tracker.prose_calls == len(endpoint.requests) == 2


async def test_validator_retries_use_validation_allowance_on_worker_thread(
    endpoint: Endpoint,
) -> None:
    tracker = tracker_for()
    endpoint.replies.extend([Reply(503), Reply(text='{"issues":[]}')])
    validation = ConsistencyValidator(endpoint.client)  # type: ignore[no-untyped-call]
    world = WorldModel()  # type: ignore[no-untyped-call]
    result = await asyncio.to_thread(
        validation.validate_story,
        "A story.",
        world,
        {},
        {},
        "en",
        generation_tracker=tracker,
    )
    assert result.passed
    assert tracker.validation_calls == tracker.total_calls == len(endpoint.events) == 2
    assert [e["budget_category"] for e in endpoint.events] == ["validation", "validation"]
    assert len(endpoint.requests) == 2


@pytest.mark.parametrize("entry", [
    "event", "round", "resume_options", "scheduled", "daily_round", "daily_invalid",
])
def test_legacy_generation_accounts_for_all_physical_calls(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    from src.ai.generator import EventGenerator
    from src.game.round.event_generator import RoundEventGenerator
    from src.game.state import PlayerState

    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    set_feature("soft_narrative_lengths", True)
    set_feature("unified_narrative_budgets", False)
    generator = EventGenerator(api_key="temporary", quality_level="fast", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    state = PlayerState.from_dict(
        {
            "player_name": "于谦",
            "week": 5,
            "age": 25,
            "character_settings": {"name": "于谦", "era": {"year": 1421}, "age": {"age": 25}},
        }
    )
    story = (
        "于谦推开北城门的木窗，重新展开那幅旧舆图。云层压得很低，巷口响起急促的脚步声。"
        "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
        "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
    )
    options = {
        "options": [
            {"text": "打开城门查看道路", "effects": {"mood": 1}},
            {"text": "持剑下楼查看", "effects": {"energy": -1}},
            {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
        ]
    }
    if entry.startswith("daily"):
        from src.game.daily_timeline import build_daily_timeline

        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
        options["options"][0]["likely_choice"] = True
    expected: list[str] = []
    if entry == "scheduled":
        endpoint.replies.extend(
            [
                Reply(503),
                Reply(503),
                Reply(text=json.dumps({"event_description": story, **options})),
            ]
        )
        engine = RoundEventGenerator(lambda: state, generator, lambda: "zh", None, None, None)
        scheduled = engine._generate_scheduled_event(
            [{"description": "查看城防", "parties": ["于谦"]}], state
        )
        assert scheduled is not None and scheduled.event_description
        expected = ["prose", "prose"]
    else:
        if entry != "resume_options":
            endpoint.replies.extend([Reply(503), Reply(text=story)])
            expected.extend(["prose", "prose"])
        if entry == "daily_invalid":
            endpoint.replies.extend([Reply(text='{"options":[]}'), Reply(text=json.dumps(options))])
            expected.append("option")
        else:
            endpoint.replies.extend([Reply(503), Reply(text=json.dumps(options))])
            expected.extend(["option", "option"])
        if entry == "event":
            event = generator.generate_event(
                state.to_dict(), language="zh", character_settings=state.character_settings
            )
        elif entry in ("round", "daily_round", "daily_invalid"):
            event = generator.generate_round_event(
                state.to_dict(), "zh", 1, "", character_settings=state.character_settings
            )
        else:
            event = generator.generate_options_only(story, state.to_dict(), language="zh")
        assert event.event_description == story and len(event.options) == 3
        if entry != "daily_invalid":
            assert [opt.text for opt in event.options] == [opt["text"] for opt in options["options"]]
    assert len(endpoint.events) == len(endpoint.requests) == len(expected)
    assert [e.get("budget_category") for e in endpoint.events] == expected


@pytest.mark.parametrize("mode,expected", [
    ("compat", 2), ("explicit", 1), ("inherited", 1), ("retry-denied", 1),
    ("exhausted", 2), ("invalid-after-retry", 2), ("daily-edit", 2), ("weekly-edit", 2),
])
def test_fast_options_share_one_physical_allowance(endpoint: Endpoint, mode: str, expected: int) -> None:
    from src.ai.generator import EventGenerator
    from tests.story_edit_case import OPTIONS, OPTIONS_REPLY, ORIGINAL

    set_feature("unified_narrative_budgets", mode == "explicit")
    generator = EventGenerator(api_key="temporary", quality_level="fast", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    tracker = tracker_for("fast") if mode == "inherited" else None
    if mode.endswith("-edit"):
        from src.ai.story_rewriter import RevisionTracker

        tracker = RevisionTracker.for_edit(generator, "zh", daily=mode == "daily-edit", original_story=ORIGINAL)
    endpoint.replies.append(Reply(503, should_retry="false" if mode == "retry-denied" else None))
    if mode == "exhausted":
        endpoint.replies.append(Reply(503))
    elif mode == "invalid-after-retry":
        endpoint.replies.append(Reply(text='{"options":[]}'))
    endpoint.replies.append(Reply(text=OPTIONS_REPLY))

    event = generator.generate_options_only(ORIGINAL, {}, generation_tracker=tracker)
    assert event.event_description == ORIGINAL and len(event.options) == 3
    assert len(endpoint.requests) == len(endpoint.events) == expected
    assert [e["budget_category"] for e in endpoint.events] == ["option"] * expected
    assert [r["sdk_retry"] for r in endpoint.requests] == [0] * expected
    if mode == "compat" or mode.endswith("-edit"):
        assert [option.text for option in event.options] == [opt["text"] for opt in OPTIONS]
    else:
        assert len(endpoint.replies) == 1
    if tracker is not None:
        assert tracker.total_calls == tracker.option_calls == expected


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("failures,allow_retry", [(1, True), (3, True), (1, False)])
def test_client_call_uses_bounded_fallback_when_enabled(
    endpoint: Endpoint, enabled: bool, failures: int, allow_retry: bool,
) -> None:
    # Disabling model switches still allows bounded retries on the same model.
    # The SDK must never insert hidden requests, including for transient errors.
    set_feature("model_fallback", enabled)
    endpoint.replies.extend([Reply(503, should_retry=None if allow_retry else "false")] * failures)
    endpoint.replies.append(Reply(text="Recovered story"))
    if failures == 1 and allow_retry:
        assert endpoint.client.call("system", "user") == "Recovered story"
    else:
        with pytest.raises(openai.APIStatusError) as caught:
            endpoint.client.call("system", "user")
        assert caught.value.status_code == 503
    attempts = min(failures + 1, 3) if allow_retry else 1
    models = ["deepseek-v4-flash", "deepseek-v4-pro", "gpt-4o-mini"]
    expected = models[:attempts] if enabled else models[:1] * attempts
    assert [r["model"] for r in endpoint.requests] == expected
    assert [r["sdk_retry"] for r in endpoint.requests] == [0] * attempts
    assert len(endpoint.events) == attempts


def test_plain_call_still_recovers_without_a_tracker(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(503, retry_ms=45), Reply()])
    assert endpoint.client.call("system", "user") == "finished."
    assert len(endpoint.requests) == len(endpoint.events) == 2
    assert endpoint.requests[1]["received"] - endpoint.requests[0]["received"] >= 0.04


def test_retry_and_fallback_do_not_multiply_outer_attempts(endpoint: Endpoint) -> None:
    set_feature("model_fallback", True)
    endpoint.replies.extend([Reply(503, "sensitive provider text")] * 18)
    with pytest.raises(ValueError) as caught:
        endpoint.client.call_with_retry("system", "user", retry_count=2)
    assert len(endpoint.events) == len(endpoint.requests) == 2
    assert [event["retry_index"] for event in endpoint.events] == [0, 1]
    assert "sensitive" not in str(caught.value) + json.dumps(endpoint.requests + endpoint.events)


def test_token_fallback_and_continuation_share_the_original_category(endpoint: Endpoint) -> None:
    tracker = tracker_for(option_call_limit=4)
    tracker.consume("option")
    endpoint.replies.extend(
        [
            Reply(503),
            Reply(400, "Invalid max_tokens value"),
            Reply(text='{"choices":[', finish="length"),
            Reply(text="]}"),
        ]
    )
    result = endpoint.client.call("system", "options", generation_tracker=tracker, max_tokens=8192)
    assert json.loads(result) == {"choices": []}
    assert len(endpoint.requests) == tracker.total_calls == tracker.option_calls == 4
    assert [e["retry_index"] for e in endpoint.events] == [0, 1, 2, 3]
    assert [e["continuation_index"] for e in endpoint.events] == [0, 0, 0, 1]
    assert [e["budget_category"] for e in endpoint.events] == ["option"] * 4
    assert [e["max_tokens"] for e in endpoint.events] == [8192, 8192, 8000, 8000]


def test_redirect_cannot_duplicate_a_completion_outside_the_budget(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(307), Reply()])
    tracker = tracker_for(prose_call_limit=1)
    tracker.consume("prose")
    with pytest.raises(openai.APIStatusError):
        endpoint.client.call("system", "user", generation_tracker=tracker)
    assert len(endpoint.requests) == len(endpoint.events) == 1


def test_unbounded_helper_accepts_one_same_origin_307(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(307, location="/v1/alias"), Reply()])
    assert endpoint.client.call("system", "helper") == "finished."
    assert [r["path"] for r in endpoint.requests] == ["/v1/chat/completions", "/v1/alias"]
    assert all(r["authenticated"] for r in endpoint.requests)
    assert endpoint.requests[0]["messages"] == endpoint.requests[1]["messages"]


def test_helper_does_not_replay_post_or_credentials_to_another_origin(endpoint: Endpoint) -> None:
    received: list[bool] = []

    class OtherOrigin(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append("Authorization" in self.headers)
            self.send_error(403)

    with ThreadingHTTPServer(("127.0.0.1", 0), OtherOrigin) as other:
        worker = threading.Thread(target=other.serve_forever, args=(0.01,))
        worker.start()
        try:
            endpoint.replies.append(Reply(307, location=f"//127.0.0.1:{other.server_port}/alias"))
            with pytest.raises(openai.APIStatusError) as failure:
                endpoint.client.call("system", "helper")
            assert failure.value.status_code == 307
            assert len(endpoint.requests) == 1
            assert not received
        finally:
            other.shutdown()
            worker.join()


def test_helper_redirect_chain_stops_after_one_hop(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(307, location="/v1/alias"), Reply(307), Reply()])
    with pytest.raises(openai.APIStatusError):
        endpoint.client.call("system", "helper")
    assert len(endpoint.requests) == 2


@pytest.mark.parametrize("limit", ["timeout", "deadline", "attempts"])
def test_explicit_budgets_never_replay_untracked_posts(endpoint: Endpoint, limit: str) -> None:
    endpoint.replies.extend([Reply(307, location="/v1/alias"), Reply()])
    if limit == "attempts":
        with pytest.raises(ValueError):
            endpoint.client.call_with_retry("system", "helper", retry_count=1)
    else:
        with pytest.raises(openai.APIStatusError):
            if limit == "timeout":
                endpoint.client.call("system", "helper", request_timeout=2)
            else:
                endpoint.client.call("system", "helper", request_deadline=time.monotonic() + 2)
    assert len(endpoint.requests) == 1


def test_token_reduction_cannot_escape_an_explicit_attempt_limit(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(400, "Invalid max_tokens value")] * 4)
    with pytest.raises(ValueError):
        endpoint.client.call_with_retry("system", "user", retry_count=2, max_tokens=8192)
    assert [r["max_tokens"] for r in endpoint.requests] == [8192, 8000]
    assert len(endpoint.events) == 2


def test_permanent_provider_errors_never_reenter_feedback_or_telemetry(
    endpoint: Endpoint,
    caplog: pytest.LogCaptureFixture,
) -> None:
    endpoint.replies.extend([Reply(400, "untrusted story", code="untrusted_story"), Reply()])
    with pytest.raises(openai.APIStatusError) as caught:
        world = WorldModel()  # type: ignore[no-untyped-call]
        validator = ConsistencyValidator(endpoint.client)  # type: ignore[no-untyped-call]
        validator.validate_story("story", world, {}, {}, "en", generation_tracker=tracker_for())
    assert len(endpoint.requests) == len(endpoint.events) == 1
    assert "untrusted" not in json.dumps(endpoint.events) + str(caught.value) + caplog.text


@pytest.mark.parametrize("cancellation", [asyncio.CancelledError, CancelledError])
def test_cancelling_a_partial_stream_cannot_retry_or_retain_a_permit(
    endpoint: Endpoint,
    cancellation: type[BaseException],
) -> None:
    endpoint.replies.extend([Reply(), Reply()])
    client = endpoint.client
    permit = client._semaphore = threading.Semaphore(1)

    def cancel(_chunk: str) -> None:
        raise cancellation()

    with pytest.raises(cancellation):
        client.call_with_retry("system", "user", stream_callback=cancel)
    assert len(endpoint.requests) == len(endpoint.events) == 1
    assert endpoint.events[0]["error_kind"] == "cancelled"
    assert permit.acquire(blocking=False)


def test_close_before_reading_a_raw_stream_releases_the_permit(endpoint: Endpoint) -> None:
    endpoint.replies.append(Reply())
    client = endpoint.client
    permit = client._semaphore = threading.Semaphore(1)
    stream = client.stream("system", "user")
    assert not permit.acquire(blocking=False)
    assert hasattr(stream, "close")
    stream.close()
    assert len(endpoint.events) == len(endpoint.requests) == 1
    assert endpoint.events[0]["error_kind"] == "cancelled"
    assert permit.acquire(blocking=False)


def test_sse_heartbeats_cannot_extend_the_story_deadline(endpoint: Endpoint) -> None:
    endpoint.replies.append(Reply(pause=0.055))
    chunks: list[str] = []
    tracker = tracker_for(total_deadline_seconds=0.15)
    started = time.monotonic()
    with pytest.raises(GenerationDeadlineExceeded):
        endpoint.client.call(
            "system", "user", stream_callback=chunks.append, generation_tracker=tracker
        )
    assert time.monotonic() - started < 0.35
    assert not chunks
    assert len(endpoint.requests) == len(endpoint.events) == tracker.total_calls == 1
    assert endpoint.events[0]["outcome"] == "failure"


@pytest.mark.parametrize("managed", [True, False])
def test_delayed_headers_cannot_restart_a_silent_sse_read_window(
    endpoint: Endpoint, managed: bool
) -> None:
    endpoint.replies.append(Reply(delay_headers=0.45, pause=0.45))
    chunks: list[str] = []
    tracker = tracker_for(total_deadline_seconds=0.60) if managed else None
    started = time.monotonic()
    with pytest.raises(GenerationDeadlineExceeded if managed else TimeoutError):
        endpoint.client.call(
            "system",
            "story",
            stream_callback=chunks.append,
            generation_tracker=tracker,
            request_timeout=None if managed else 0.60,
        )
    # Header time and the first idle SSE read share the same 600ms allowance.
    assert time.monotonic() - started < 0.82
    assert not chunks
    assert len(endpoint.requests) == len(endpoint.events) == 1
    assert endpoint.events[0]["outcome"] == "failure"


def test_exhausted_automatic_retries_stop_before_a_fourth_send(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(503), Reply(503), Reply(503), Reply()])
    endpoint.client.client = endpoint.client.require_openai_client().with_options(max_retries=6)
    with pytest.raises(openai.APIStatusError):
        endpoint.client.call("system", "user")
    assert len(endpoint.events) == len(endpoint.requests) == 3


def test_master_cut_cannot_start_a_new_window_at_the_deadline(endpoint: Endpoint) -> None:
    now = [3.0]
    tracker = GenerationCallTracker(
        resolve_narrative_budget("round", "generate", "master", "zh"), clock=lambda: now[0]
    )

    def account_for_wait(_: str) -> None:
        now[0] += 240

    endpoint.replies.extend([Reply(text="雨打在", finish="length"), Reply(text="门上。")])
    with pytest.raises(GenerationDeadlineExceeded):
        endpoint.client.call(
            "system", "user", generation_tracker=tracker, stream_callback=account_for_wait
        )
    assert len(endpoint.requests) == len(endpoint.events) == tracker.total_calls == 1


def test_tracker_deadline_also_bounds_a_more_generous_explicit_deadline(endpoint: Endpoint) -> None:
    client = endpoint.client
    client._semaphore = threading.Semaphore(0)
    tracker = tracker_for(total_deadline_seconds=0.1)
    with pytest.raises(GenerationDeadlineExceeded):
        client.call(
            "system", "user", generation_tracker=tracker, request_deadline=time.monotonic() + 1
        )
    assert not endpoint.requests and not endpoint.events


def test_a_longer_tracker_deadline_cannot_extend_an_explicit_deadline(endpoint: Endpoint) -> None:
    client = endpoint.client
    client._semaphore = threading.Semaphore(0)
    with pytest.raises(TimeoutError):
        client.call(
            "system",
            "user",
            generation_tracker=tracker_for(),
            request_deadline=time.monotonic() + 0.1,
        )
    assert not endpoint.requests and not endpoint.events


def test_continuation_remembers_its_own_allowance_after_a_nested_call(endpoint: Endpoint) -> None:
    tracker = tracker_for()
    tracker.consume("option")
    endpoint.replies.extend(
        [
            Reply(text='{"choices":[', finish="length"),
            Reply(text="checked"),
            Reply(text="]}"),
        ]
    )

    def on_chunk(chunk: str) -> None:
        if chunk.startswith("{"):
            tracker.consume("validation")
            assert endpoint.client.call("s", "check", generation_tracker=tracker) == "checked"

    result = endpoint.client.call(
        "s", "options", stream_callback=on_chunk, generation_tracker=tracker
    )
    assert json.loads(result) == {"choices": []}
    assert (tracker.prose_calls, tracker.option_calls, tracker.validation_calls) == (0, 2, 1)
    assert [e["budget_category"] for e in endpoint.events] == ["validation", "option", "option"]


@pytest.mark.parametrize(("outer", "nested"), [("prose", "option"), ("option", "prose")])
def test_provider_filter_keeps_its_category_after_a_nested_call(
    endpoint: Endpoint,
    outer: CallCategory,
    nested: CallCategory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.observability.story_delivery import delivery_scope
    from src.observability.story_policy_shadow import _PENDING

    monkeypatch.setenv("STORY_POLICY_SHADOW_PERCENT", "100")
    caplog.set_level(logging.INFO, logger="diagnostic.story_policy_shadow")
    tracker = tracker_for()
    tracker.consume(outer)
    # A valid earlier frame prompts the nested call. Text arriving in the
    # filtering frame itself must never reach the subscriber.
    frames = [
        {"choices": [{"index": 0, "delta": {"content": "opening"}}]},
        {"choices": [{"index": 0, "delta": {"content": "sensitive"}, "finish_reason": "content_filter"}]},
    ]
    data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
    endpoint.replies.extend([Reply(raw_response=data, error_content_type="text/event-stream"), Reply()])

    def on_chunk(chunk: str) -> None:
        assert chunk == "opening"
        tracker.consume(nested)
        assert endpoint.client.call("s", "nested", generation_tracker=tracker) == "finished."

    with delivery_scope(tracker.budget, "daily") as job:
        with pytest.raises(ValueError, match="finish reason"):
            endpoint.client.call("s", "outer", stream_callback=on_chunk, generation_tracker=tracker)
    assert [e["budget_category"] for e in endpoint.events] == [nested, outer]
    assert job.counts.calls == tracker.total_calls == len(endpoint.requests) == 2
    assert job.counts.prose_calls == job.counts.option_calls == 1
    assert job.counts.usage_calls == 0 and job.counts.uncached_prompt_tokens is None
    _PENDING.join()
    pairs = [
        record.__dict__["event_data"]
        for record in caplog.records
        if getattr(record, "event_data", {}).get("phase") == "provider_part"
    ]
    assert [p["old_action"] for p in pairs] == (["filter"] if outer == "prose" else [])
    assert "sensitive" not in json.dumps(pairs)


def test_distinct_workers_do_not_spend_each_others_reservations(endpoint: Endpoint) -> None:
    tracker = tracker_for()
    endpoint.replies.extend([Reply(), Reply()])
    at_boundary = threading.Barrier(2)

    def generate(category: Any) -> str:
        tracker.consume(category)
        at_boundary.wait(timeout=2)
        return endpoint.client.call("system", category, generation_tracker=tracker)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(generate, ("validation", "option"))) == ["finished.", "finished."]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (0, 1, 1)
    assert sorted(e["budget_category"] for e in endpoint.events) == ["option", "validation"]


def test_retry_opt_out_wins_over_provider_text_matching_token_error(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(503, "Invalid max_tokens value", should_retry="false"), Reply()])
    with pytest.raises(openai.APIStatusError):
        endpoint.client.call("system", "user", max_tokens=8192)
    assert len(endpoint.requests) == len(endpoint.events) == 1


def test_disconnected_transport_can_recover_within_remaining_allowance(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(0), Reply()])
    tracker = tracker_for("fast")
    assert endpoint.client.call("system", "user", generation_tracker=tracker) == "finished."
    assert len(endpoint.events) == tracker.prose_calls == len(endpoint.requests) == 2
    assert endpoint.requests[1]["received"] - endpoint.requests[0]["received"] >= 0.35


@pytest.mark.parametrize("wrapper", [False, True])
def test_unencodable_payload_keeps_the_reserved_slot_and_emits_no_model_event(
    endpoint: Endpoint, wrapper: bool
) -> None:
    tracker = tracker_for("fast")
    tracker.consume("option")
    # An SDK-local serialization error must not look like a provider outage.
    invalid_temperature: Any = object()
    call = endpoint.client.call_with_retry if wrapper else endpoint.client.call
    with pytest.raises(TypeError):
        call("system", "options", temperature=invalid_temperature, generation_tracker=tracker)
    assert tracker.total_calls == len(endpoint.requests) == len(endpoint.events) == 0
    endpoint.replies.append(Reply())
    tracker.consume("option")
    assert endpoint.client.call("system", "options", generation_tracker=tracker) == "finished."
    assert tracker.option_calls == len(endpoint.requests) == len(endpoint.events) == 1
    assert endpoint.events[0]["budget_category"] == "option"


@pytest.mark.parametrize("body,media", [
    ("   ", "text/plain"),
    ("not-json", "application/json"),
    ('{"error":{"message":"private-provider-text"}}', "application/json"),
    ('{"choices":[]}', "application/json"),
    ('{"choices":[null]}', "application/json"),
    ('{"choices":[{"finish_reason":"stop"}]}', "application/json"),
    ('{"choices":[{"finish_reason":"stop","message":null}]}', "application/json"),
    ('{"choices":[{"finish_reason":"stop","message":{"content":["private-provider-text"]}}]}',
     "application/json"),
])
def test_invalid_http_200_is_a_counted_provider_failure(endpoint: Endpoint, body, media):
    tracker = tracker_for()
    endpoint.replies.append(Reply(raw_response=body, error_content_type=media))
    with pytest.raises(ValueError, match="Invalid response") as failure:
        endpoint.client.call("system", "private-story", max_tokens=512, generation_tracker=tracker)
    assert len(endpoint.requests) == tracker.total_calls == 1
    event, = endpoint.events
    assert (event["outcome"], event["error_kind"]) == ("failure", "invalid_output")
    assert event["output_size"] in (0, None)
    assert event["continuation_index"] == 0 and event["max_tokens"] == 512
    for private in ("private-provider-text", "private-story"):
        assert private not in str(failure.value) and private not in json.dumps(event)


def test_invalid_completion_retries_with_the_existing_budget_and_keeps_usage(endpoint: Endpoint):
    tracker = tracker_for()
    usage = {"prompt_tokens": 201, "completion_tokens": 3, "total_tokens": 204}
    endpoint.replies.extend([
        Reply(raw_response=json.dumps({"choices": [], "usage": usage})),
        Reply(text="最终收到了完整的回信。"),
    ])
    text = endpoint.client.call_with_retry("system", "user", generation_tracker=tracker)
    assert text == "最终收到了完整的回信。"
    assert tracker.total_calls == len(endpoint.requests) == len(endpoint.events) == 2
    failed, passed = endpoint.events
    assert failed["total_tokens"] == 204 and failed["error_kind"] == "invalid_output"
    assert passed["outcome"] == "success"
    assert all(event["continuation_index"] == 0 for event in endpoint.events)


@pytest.mark.parametrize("broken", [
    '{"choices":[null]}',
    '{"choices":[{"delta":{"content":["private-provider-text"]}}]}',
    '{"choices":[{"finish_reason":null,"delta":null}]}',
    "not-json",
])
def test_malformed_stream_never_replays_or_publishes_invalid_data(endpoint: Endpoint, broken):
    tracker = tracker_for()
    start = '{"choices":[{"index":0,"delta":{"content":"序章。"},"finish_reason":null}]}'
    end = '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}'
    frames = "".join(f"data: {value}\n\n" for value in (start, broken, end, "[DONE]"))
    endpoint.replies.append(Reply(raw_response=frames, error_content_type="text/event-stream"))
    shown = []
    with pytest.raises(ValueError, match="Invalid response"):
        endpoint.client.call_with_retry(
            "system", "private-story", generation_tracker=tracker, stream_callback=shown.append,
        )
    assert shown == ["序章。"]
    assert len(endpoint.requests) == tracker.total_calls == 1
    event, = endpoint.events
    assert event["outcome"] == "failure" and event["error_kind"] == "invalid_output"
    assert event["output_size"] == len("序章。")
    assert "private-provider-text" not in json.dumps(event)


@pytest.mark.parametrize("message", ["oops", False, 3, [], {}, {"content": None}, {"content": "   "}])
@pytest.mark.parametrize("reason", ["stop", "length"])
def test_non_text_response_cannot_start_a_continuation(endpoint: Endpoint, message, reason):
    tracker = tracker_for()
    body = {"choices": [{"index": 0, "finish_reason": reason, "message": message}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}}
    endpoint.replies.extend([Reply(raw_response=json.dumps(body)), Reply(text="read the note.")])
    with pytest.raises(ValueError, match="Invalid response"):
        endpoint.client.call("system", "user", generation_tracker=tracker)
    event, = endpoint.events
    assert (event["error_kind"], event["finish_reason"], event["total_tokens"]) == (
        "invalid_output", reason, 11
    )
    assert len(endpoint.requests) == tracker.total_calls == 1


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_malformed_terminal_keeps_usage_and_reason(endpoint: Endpoint, reason):
    tracker = tracker_for()
    start = {"choices": [{"index": 0, "delta": {"content": "序章。"}}]}
    stop = {"choices": [{"index": 0, "delta": {"content": ["invalid"]}, "finish_reason": reason}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}}
    frames = "".join(f"data: {json.dumps(value)}\n\n" for value in (start, stop))
    endpoint.replies.append(Reply(raw_response=frames, error_content_type="text/event-stream"))
    shown = []
    with pytest.raises(ValueError, match="Invalid response"):
        endpoint.client.call_with_retry("system", "user", generation_tracker=tracker, stream_callback=shown.append)
    event, = endpoint.events
    assert (event["error_kind"], event["finish_reason"], event["total_tokens"]) == (
        "invalid_output", reason, 11
    )
    assert len(endpoint.requests) == tracker.total_calls == 1 and shown == ["序章。"]


@pytest.mark.parametrize("fragments,reason,usage,expected", [
    ([], None, False, "invalid_output"),
    ([], None, True, "invalid_output"),
    ([""], "stop", True, "invalid_output"),
    (["\n", "\u3000\t"], "stop", True, "invalid_output"),
    ([" "], "length", True, "invalid_output"),
    (["还没有"], "length", True, "truncated"),
    (["第一句。"], "content_filter", True, "invalid_output"),
    (["A private ending."], None, True, "invalid_output"),
    (["第一句。"], "unlisted-reason", True, "invalid_output"),
    (["\n", "第一", "句。", "\t"], "stop", True, None),
    (["A private ending."], "stop", False, None),
])
def test_raw_stream_reports_the_text_outcome_without_rewriting_sdk_chunks(
    endpoint: Endpoint, fragments: list[str], reason: str | None, usage: bool, expected: str | None
) -> None:
    frames: list[dict[str, Any]] = [
        {"choices": [{"index": 0, "delta": {"content": text}}]} for text in fragments
    ]
    if reason:
        frames.append({"choices": [{"index": 0, "finish_reason": reason}]})
    if usage:
        frames.append({"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}})
    data = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
    endpoint.replies.append(Reply(raw_response=data, error_content_type="text/event-stream"))
    tracker = tracker_for()
    chunks = list(endpoint.client.stream("system", "private request", generation_tracker=tracker))
    assert len(chunks) == len(frames)
    assert [c.choices[0].delta.content for c in chunks[:len(fragments)]] == fragments
    if reason:
        assert chunks[len(fragments)].choices[0].finish_reason == reason
    event, = endpoint.events
    assert len(endpoint.requests) == tracker.total_calls == 1
    assert event["output_size"] == sum(map(len, fragments))
    assert event["total_tokens"] == (11 if usage else None)
    assert event["finish_reason"] == ("unknown" if reason == "unlisted-reason" else reason)
    assert event["outcome"] == ("failure" if expected else "success")
    assert event["error_kind"] == expected
    assert "private" not in json.dumps(event) and "unlisted-reason" not in json.dumps(event)


@pytest.mark.parametrize("annotated", [False, True])
def test_opening_accepts_terminal_without_delta_and_annotation(endpoint: Endpoint, annotated):
    from src.ai.narrative_body import opening_stream

    text = "清晨，码头下起了小雨。"
    start = {"choices": [{"index": 0, "delta": {"content": json.dumps({"opening_story": text})}}]}
    data = [start, {"choices": [{"index": 0, "finish_reason": "stop"}]}]
    if annotated:
        data.append({"choices": [{"index": 0, "delta": None, "finish_reason": None,
                                  "content_filter_results": {"hate": {"filtered": False}}}]})
    data.append({"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}})
    frames = "".join(f"data: {json.dumps(value)}\n\n" for value in data) + "data: [DONE]\n\n"
    endpoint.replies.append(Reply(raw_response=frames, error_content_type="text/event-stream"))
    assert list(opening_stream(endpoint.client.stream("system", "user"))) == [text]
    event, = endpoint.events
    assert event["outcome"] == "success" and event["total_tokens"] == 11


@pytest.mark.parametrize("reason", ["content_filter", "length"])
def test_second_stop_cannot_erase_terminal_failure(endpoint: Endpoint, reason):
    data = [
        {"choices": [{"index": 0, "delta": {"content": "序章。"}, "finish_reason": reason}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    frames = "".join(f"data: {json.dumps(value)}\n\n" for value in data) + "data: [DONE]\n\n"
    endpoint.replies.append(Reply(raw_response=frames, error_content_type="text/event-stream"))
    shown = []
    with pytest.raises(ValueError, match="Invalid response"):
        endpoint.client.call_with_retry("system", "user", stream_callback=shown.append)
    event, = endpoint.events
    assert event["outcome"] == "failure" and event["finish_reason"] == reason
    assert len(endpoint.requests) == 1
    assert shown == ([] if reason == "content_filter" else ["序章。"])


def test_a_second_body_after_stop_is_not_a_valid_preview(endpoint: Endpoint):
    frames = [
        {"choices": [{"delta": {"content": part}, "finish_reason": "stop"}]}
        for part in ("孩子走到渡口。", "雨" * 700 + "。")
    ]
    data = "".join(f"data: {json.dumps(row)}\n\n" for row in frames) + "data: [DONE]\n\n"
    endpoint.replies.append(Reply(raw_response=data, error_content_type="text/event-stream"))
    shown = []
    with pytest.raises(ValueError, match="after finish"):
        endpoint.client.call_with_retry("system", "user", stream_callback=shown.append)
    event, = endpoint.events
    assert len(endpoint.requests) == 1 and shown == ["孩子走到渡口。"]
    assert event["error_kind"] == "invalid_output" and event["finish_reason"] == "stop"


def test_invalid_response_after_a_send_still_uses_a_call(endpoint: Endpoint) -> None:
    tracker = tracker_for("fast")
    endpoint.replies.extend([Reply(finish="invalid"), Reply()])
    result = endpoint.client.call_with_retry("system", "user", generation_tracker=tracker)
    assert result == "finished."
    assert tracker.prose_calls == len(endpoint.requests) == len(endpoint.events) == 2
    assert [event["outcome"] for event in endpoint.events] == ["failure", "success"]


def test_deadline_expiring_while_encoding_payload_stops_before_dispatch(endpoint: Endpoint) -> None:
    endpoint.replies.append(Reply())
    prompt = "灯" * 2_000_000
    tracker = tracker_for(total_deadline_seconds=0.1)
    encoded_sizes: list[int] = []

    def expire_before_dispatch(request: Any) -> None:
        # HTTPX has encoded the body. Expire the deadline before check_dispatch_time
        # so even fast encoders cannot start a socket write.
        encoded_sizes.append(len(request.content))
        time.sleep(tracker.remaining_seconds or 0)

    hooks = endpoint.client.require_openai_client()._client.event_hooks["request"]
    hooks.insert(0, expire_before_dispatch)
    try:
        with pytest.raises(GenerationDeadlineExceeded):
            endpoint.client.call("system", prompt, generation_tracker=tracker)
    finally:
        hooks.remove(expire_before_dispatch)
    assert len(encoded_sizes) == 1 and encoded_sizes[0] > len(prompt)
    assert not endpoint.requests
    assert not endpoint.events
    assert tracker.total_calls == 0


async def test_async_handoff_and_unreserved_work_cannot_steal_a_validation_call(
    endpoint: Endpoint,
) -> None:
    tracker = tracker_for()
    endpoint.replies.extend([Reply(), Reply()])
    tracker.consume("validation")
    # A parallel request without the caller's context is a new prose call.
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(
            endpoint.client.call, "system", "story", generation_tracker=tracker
        ).result(timeout=2)
    assert result == "finished."
    assert (
        await asyncio.to_thread(endpoint.client.call, "system", "check", generation_tracker=tracker)
        == "finished."
    )
    assert [e["budget_category"] for e in endpoint.events] == ["prose", "validation"]
    assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 0)


@pytest.mark.parametrize("tracked", [False, True])
def test_retry_limit_includes_truncation_after_fallback(endpoint: Endpoint, tracked: bool) -> None:
    set_feature("model_fallback", True)
    tracker = tracker_for() if tracked else None
    endpoint.replies.extend(
        [Reply(503), Reply(text="The lantern", finish="length"), Reply(text=" went out.")]
    )
    with pytest.raises((ValueError, GenerationBudgetExceeded)):
        endpoint.client.call_with_retry(
            "system", "user", retry_count=2, generation_tracker=tracker, language="en"
        )
    assert len(endpoint.requests) == len(endpoint.events) == 2
    assert [r["model"] for r in endpoint.requests] == ["deepseek-v4-flash", "deepseek-v4-pro"]
    if tracker:
        assert tracker.total_calls == tracker.prose_calls == 2


def test_retry_wrapper_preserves_reserved_category_without_phantom_prose(
    endpoint: Endpoint,
) -> None:
    tracker = tracker_for(option_call_limit=2)
    tracker.consume("option")
    endpoint.replies.extend([Reply(503), Reply(text='{"options":[]}')])
    result = endpoint.client.call_with_retry(
        "system", "user", retry_count=2, generation_tracker=tracker
    )
    assert result == '{"options":[]}'
    assert tracker.total_calls == tracker.option_calls == len(endpoint.requests) == 2
    assert [event["budget_category"] for event in endpoint.events] == ["option", "option"]


def test_interleaved_trackers_do_not_lose_an_outer_reservation(endpoint: Endpoint) -> None:
    options, judge = tracker_for(), tracker_for()
    options.consume("option")
    judge.consume("validation")
    endpoint.replies.extend([Reply(), Reply()])
    endpoint.client.call("system", "check", generation_tracker=judge)
    endpoint.client.call("system", "options", generation_tracker=options)
    assert judge.total_calls == judge.validation_calls == 1
    assert options.total_calls == options.option_calls == 1
    assert [e["budget_category"] for e in endpoint.events] == ["validation", "option"]


def test_callback_failure_never_replaces_already_visible_prose(endpoint: Endpoint) -> None:
    chunks: list[str] = []
    endpoint.replies.extend([Reply(text="visible"), Reply(text="different ending")])

    def read(text: str) -> None:
        chunks.append(text)
        raise RuntimeError("consumer stopped")

    with pytest.raises(RuntimeError, match="consumer stopped"):
        endpoint.client.call_with_retry("system", "user", stream_callback=read, retry_count=2)
    assert chunks == ["visible"]
    assert len(endpoint.events) == len(endpoint.requests) == 1


@pytest.mark.parametrize("raw", [False, True])
def test_untracked_stream_heartbeats_cannot_renew_a_request_timeout(
    endpoint: Endpoint, raw: bool
) -> None:
    endpoint.replies.append(Reply(pause=0.05))
    chunks: list[str] = []
    with pytest.raises(TimeoutError):
        if raw:
            list(endpoint.client.stream("system", "story", request_timeout=0.16))
        else:
            endpoint.client.call(
                "system", "story", request_timeout=0.16, stream_callback=chunks.append
            )
    assert not chunks
    assert len(endpoint.events) == len(endpoint.requests) == 1


def test_timeout_shared_with_nested_retry_and_backoff(endpoint: Endpoint) -> None:
    endpoint.replies.extend([Reply(503, retry_ms=700), Reply()])
    with pytest.raises(TimeoutError):
        endpoint.client.call_with_retry("system", "text", retry_count=2, request_timeout=0.2)
    assert len(endpoint.events) == len(endpoint.requests) == 1


def test_two_actual_fast_sends_prevent_an_outer_retry_wrapper(endpoint: Endpoint) -> None:
    tracker = tracker_for("fast")
    endpoint.replies.extend([Reply(), Reply(), Reply()])
    for _ in range(2):
        tracker.consume("prose")
        assert endpoint.client.call("system", "text", generation_tracker=tracker) == "finished."
    with pytest.raises(GenerationBudgetExceeded):
        endpoint.client.call_with_retry("system", "text", retry_count=2, generation_tracker=tracker)
    assert len(endpoint.events) == len(endpoint.requests) == tracker.total_calls == 2


@pytest.mark.parametrize("daily", [False, True])
def test_edit_options_inherit_the_original_work_deadline(
    endpoint: Endpoint, db_engine: Any, monkeypatch: pytest.MonkeyPatch, daily: bool
) -> None:
    from scripts.model_smoke import _create_owned_fixture
    from src.ai.budgets import _DEADLINES
    from src.ai.generator import EventGenerator
    from src.ai.models import GameEvent
    from src.api.routers.gameplay.sse_helpers import rewrite_current_story
    from src.database.models import SessionLocal
    from src.database.singletons import get_game_db
    from src.game.daily_timeline import build_daily_timeline
    from src.game.game_loop import GameLoop
    from src.game.state import PlayerState
    from tests.story_edit_case import EDIT, OPTIONS, OPTIONS_REPLY, ORIGINAL, UPDATED

    monkeypatch.setitem(SessionLocal.kw, "bind", db_engine)
    # Stay below the option request's normal 45s ceiling. No fake clock,
    # provider, validation or persistence layer is substituted.
    monkeypatch.setitem(_DEADLINES, "expert", 30)
    for flag in (
        "daily_recommended_prefetch",
        "daily_world_projection_v1",
        "unified_narrative_budgets",
    ):
        set_feature(flag, False)
    uid, game_id = _create_owned_fixture(language="zh", constraint_level="expert")
    state = PlayerState.from_dict(
        {"player_name": "于谦", "age": 25, "week": 2, "character_settings": {"name": "于谦"}}
    )
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
    state.current_event_data = GameEvent.model_validate(
        {
            "event_id": "chapter-1",
            "revision": 1,
            "story_date": state.timeline["current_date"] if state.timeline else "",
            "event_description": ORIGINAL,
            "options": OPTIONS,
        }
    ).model_dump()
    db = get_game_db()
    assert db.save_game_progress(game_id, state)
    endpoint.replies.extend([Reply(text=UPDATED, delay_headers=0.2), Reply(text=OPTIONS_REPLY)])
    generator = EventGenerator(api_key="temporary", quality_level="expert", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    loop = GameLoop(language="zh", ai_generator=generator, quality_level="expert")
    try:
        loop.game_id = game_id
        saved = db.load_saved_game(game_id, uid)
        assert saved is not None
        loop.load_game(saved)
        edit: dict[str, Any] = dict(EDIT)
        result = rewrite_current_story(loop, game_id, **edit)
        assert result["persisted"] and result["new_story"] == UPDATED
        assert len(endpoint.requests) == len(endpoint.events) == 2
        assert [e.get("budget_category") for e in endpoint.events] == ["prose", "option"]
        first, second = (float(req["read_timeout"]) for req in endpoint.requests)
        assert 0 < second < first - 0.15 < 30
    finally:
        loop.shutdown()


@pytest.mark.parametrize("regenerate", [False, True])
def test_fast_weekly_revisions_share_the_physical_prose_allowance(
    endpoint: Endpoint, regenerate: bool
) -> None:
    from src.ai.story_exceptions import StoryRewriteFailure
    from src.ai.story_rewriter import StoryRewriter
    from tests.story_edit_case import ORIGINAL, UPDATED

    set_feature("unified_narrative_budgets", False)
    endpoint.replies.extend([Reply(503), Reply(503), Reply(text=UPDATED)])
    rewriter = StoryRewriter(endpoint.client, quality_level="fast")
    if regenerate:
        result = rewriter.regenerate_story({"week": 2}, {}, "")
        assert result != UPDATED
    else:
        with pytest.raises(StoryRewriteFailure):
            rewriter.rewrite_story_segment(ORIGINAL, ORIGINAL, "调整语气", {}, "")
    assert len(endpoint.requests) == len(endpoint.events) == 2
    assert [e["budget_category"] for e in endpoint.events] == ["prose", "prose"]


@pytest.mark.parametrize("first", ["busy", "malformed", "cut"])
def test_custom_effects_share_one_allowance_across_provider_and_json_retries(
    endpoint: Endpoint, first: str
) -> None:
    from src.ai.generator import EventGenerator
    from src.ai.story_exceptions import StoryContinuationFailure
    from src.game.story_service import StoryService
    from src.observability.story_delivery import delivery_scope

    generator = EventGenerator(api_key="temporary", quality_level="expert", use_cache=False)
    generator.ai_client.require_openai_client().close()
    generator.ai_client.client = endpoint.client.require_openai_client()
    service = StoryService(generator, language="zh")
    opening = {
        "busy": Reply(503),
        "malformed": Reply(text="{}"),
        "cut": Reply(text='{"mood":', finish="length"),
    }[first]
    endpoint.replies.extend([opening, Reply(503), Reply(text='{"mood":0,"energy":1,"knowledge":2}')])
    with delivery_scope(generator, "weekly_custom_choice") as delivery:
        with pytest.raises(StoryContinuationFailure):
            service.generate_custom_choice_effects("于谦登上城楼。", "向北眺望。")
    assert len(endpoint.requests) == len(endpoint.events) == delivery.counts.calls == 2
    assert all(row.get("budget_category") == "auxiliary" for row in endpoint.events)
    assert delivery.counts.prose_calls == delivery.counts.repairs == 0
    assert delivery.counts.continuations == 0 and not delivery.counts.truncated
    assert delivery.counts.usage_calls == 0 and delivery.counts.prompt_tokens is None


@pytest.mark.parametrize("mode", ["plain", "retry", "raw"])
def test_auxiliary_attempt_limit_is_shared_by_every_transport_and_reset_on_exit(
    endpoint: Endpoint, mode: str
) -> None:
    from src.ai.provider_attempts import bind_choice_auxiliary

    tracker = tracker_for()
    endpoint.replies.extend([Reply(), Reply(503), Reply(text="another job")])

    def helper() -> None:
        assert endpoint.client.call("s", "first") == "finished."
        if mode == "raw":
            list(endpoint.client.stream("s", "second"))
        elif mode == "retry":
            endpoint.client.call_with_retry("s", "second", retry_count=5)
        else:
            endpoint.client.call("s", "second")

    run = bind_choice_auxiliary(helper, limit=2, tracker=tracker)
    with pytest.raises((ValueError, openai.APIStatusError)):
        run()
    assert len(endpoint.requests) == len(endpoint.events) == 2
    assert all(row.get("budget_category") == "auxiliary" for row in endpoint.events)
    assert tracker.prose_calls == tracker.validation_calls == tracker.option_calls == 0
    assert endpoint.client.call("s", "other job") == "another job"
    assert "budget_category" not in endpoint.events[-1]
