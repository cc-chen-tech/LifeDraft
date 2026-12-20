"""Usage telemetry contracts for story-generation provider calls."""

import logging
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import openai
import pytest

from src.ai.client import AIClient
from src.observability.request_context import RequestContext, current_request_context, request_context
from src.observability.story_delivery import observe_story_delivery
pytestmark = [pytest.mark.unit]


@contextmanager
def _capture_model_events(caplog):
    """Capture the dedicated non-propagating model logger in isolation."""
    logger = logging.getLogger("model")
    previous_propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate = previous_propagate


def _response(content: str = "ok"):
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=30,
            total_tokens=150,
            prompt_cache_hit_tokens=100,
            prompt_cache_miss_tokens=20,
        ),
    )


def test_non_streaming_call_reports_cache_usage_without_prompt_content():
    def create(**_kwargs):
        return _response()

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = fake_client
    usage = []

    assert client.call("system", "secret story", usage_callback=usage.append) == "ok"

    assert usage[0].model == "deepseek-v4-flash"
    assert usage[0].prompt_cache_hit_tokens == 100
    assert usage[0].prompt_cache_miss_tokens == 20
    assert not hasattr(usage[0], "prompt")


def test_streaming_v4_request_includes_usage_and_reports_terminal_usage():
    terminal = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
        usage=SimpleNamespace(
            prompt_tokens=50,
            completion_tokens=10,
            total_tokens=60,
            prompt_cache_hit_tokens=45,
            prompt_cache_miss_tokens=5,
        ),
    )
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hello"), finish_reason=None)],
            usage=None,
        ),
        terminal,
    ]
    captured_kwargs = {}

    def create(**kwargs):
        captured_kwargs.update(kwargs)
        return iter(chunks)

    client = AIClient(api_key="test", model="deepseek-v4-pro")
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    usage = []

    assert client.call("system", "secret story", stream_callback=lambda _text: None, usage_callback=usage.append) == "hello"

    assert captured_kwargs["stream_options"] == {"include_usage": True}
    assert usage[0].streamed is True
    assert usage[0].prompt_cache_hit_tokens == 45


@pytest.fixture
def raw_stream_client():
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hello"), finish_reason=None)],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=1, total_tokens=5),
        ),
    ]
    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kwargs: iter(chunks)))
    )

    return client


def test_raw_stream_emits_one_terminal_success_event(caplog, raw_stream_client):
    client = raw_stream_client
    with _capture_model_events(caplog), request_context(
        RequestContext(request_id="req-stream-1", operation_id="op-stream-1")
    ), caplog.at_level(logging.INFO, logger="model"):
        assert [chunk.choices[0].delta.content for chunk in client.stream("system", "story")] == [
            "hello",
            None,
        ]

    events = [record.model_event for record in caplog.records if hasattr(record, "model_event")]
    assert len(events) == 1
    assert events[0]["outcome"] == "success"
    assert events[0]["streamed"] is True
    assert events[0]["output_size"] == 5
    assert events[0]["total_tokens"] == 5
    assert events[0]["request_id"] == "req-stream-1"


def test_ai_client_emits_correlated_success_event_without_prompt_content(caplog, monkeypatch):
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kwargs: _response("safe output"))
        )
    )

    with _capture_model_events(caplog), request_context(
        RequestContext(
            request_id="req-ai-1",
            operation_id="op-ai-1",
            feature="story_generation",
            operation="continuation",
        )
    ), caplog.at_level(logging.INFO, logger="model"):
        assert client.call("private system", "private story") == "safe output"

    events = [record.model_event for record in caplog.records if hasattr(record, "model_event")]
    assert len(events) == 1
    assert events[0]["request_id"] == "req-ai-1"
    assert events[0]["operation_id"] == "op-ai-1"
    assert events[0]["feature"] == "story_generation"
    assert events[0]["operation"] == "continuation"
    assert events[0]["model"] == "deepseek-v4-flash"
    assert events[0]["outcome"] == "success"
    assert events[0]["total_tokens"] == 150
    assert "private story" not in str(events[0])


def test_ai_client_emits_terminal_failure_event_for_provider_error(caplog, monkeypatch):
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    error = openai.APIError(
        "Authorization: Bearer sk-secret; private story",
        request=httpx.Request("POST", "https://example.test/v1/chat/completions"),
        body=None,
    )
    error.status_code = 429

    def create(**_kwargs):
        raise error

    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    with _capture_model_events(caplog), request_context(
        RequestContext(request_id="req-ai-2")
    ), caplog.at_level(logging.INFO, logger="model"):
        with pytest.raises(openai.APIError):
            client.call("system", "private story")

    events = [record.model_event for record in caplog.records if hasattr(record, "model_event")]
    assert len(events) == 1
    assert events[0]["outcome"] == "failure"
    assert events[0]["error_kind"] == "rate_limit"
    assert events[0]["http_status"] == 429
    assert "sk-secret" not in events[0]["error_message"]
    assert "private story" not in str(events[0])


def test_outer_retry_index_is_preserved_in_terminal_events(caplog, monkeypatch):
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    retry_error = openai.APIError("temporary provider failure", request=httpx.Request("POST", "https://example.test/v1/chat/completions"), body=None)
    responses = iter([retry_error, _response("recovered")])

    def create(**_kwargs):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    with _capture_model_events(caplog), request_context(
        RequestContext(request_id="req-retry-1", operation_id="op-retry-1")
    ), caplog.at_level(logging.INFO, logger="model"):
        assert client.call_with_retry("system", "private story", retry_count=2) == "recovered"

    events = [record.model_event for record in caplog.records if hasattr(record, "model_event")]
    assert [event["outcome"] for event in events] == ["failure", "success"]
    assert [event["retry_index"] for event in events] == [0, 1]
    assert [event["attempt"] for event in events] == [1, 2]


def test_call_json_emits_validation_failure_without_model_payload(caplog, monkeypatch):
    monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "false")
    client = AIClient(api_key="test", model="deepseek-v4-flash")
    client.client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kwargs: _response("not json"))
        )
    )

    with _capture_model_events(caplog), request_context(
        RequestContext(request_id="req-json-1", operation_id="op-json-1")
    ), caplog.at_level(logging.INFO, logger="model"):
        assert client.call_json("private system", "private story") is None

    events = [record.model_event for record in caplog.records if hasattr(record, "model_event")]
    assert [event["outcome"] for event in events] == ["success", "failure"]
    assert events[-1]["phase"] == "validation"
    assert events[-1]["operation"] == "json_parse"
    assert events[-1]["error_kind"] == "invalid_output"
    assert events[-1]["request_id"] == "req-json-1"
    assert "private story" not in str(events)


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": False, "completion_tokens": 0, "total_tokens": 0},
    {"prompt_tokens": 3.9, "completion_tokens": 0, "total_tokens": 3},
    SimpleNamespace(prompt_tokens=12, completion_tokens=4, total_tokens=0),
])
def test_callback_does_not_turn_invalid_usage_into_billable_counts(usage):
    captured = []
    AIClient._emit_usage(usage, "test", True, captured.append)
    assert len(captured) == 1
    assert captured[0].total_tokens is None
    assert captured[0].prompt_tokens is None
    assert captured[0].completion_tokens is None


@pytest.mark.parametrize("consumer, close", [
    (RequestContext("req-b", "op-b", user_id=26, game_id=34), False),
    (RequestContext("req-b", "op-b", user_id=26, game_id=34), True),
    (RequestContext("req-a", "op-a", user_id=20, game_id=11), False),
])
def test_deferred_stream_keeps_origin_and_never_charges_a_different_delivery(
    caplog, raw_stream_client, consumer, close
):
    origin = RequestContext("req-a", "op-a", user_id=20, game_id=11)
    with request_context(origin):
        stream = raw_stream_client.stream("system", "story")

    @observe_story_delivery("choice")
    def consume():
        if close:
            next(stream)
            next(stream)
            stream.close()
        else:
            assert len(list(stream)) == 2
        assert current_request_context() == consumer
        return "另一篇故事"

    with _capture_model_events(caplog), request_context(consumer), caplog.at_level(logging.INFO):
        consume()
    event, = [r.model_event for r in caplog.records if hasattr(r, "model_event")]
    story, = [r.event_data for r in caplog.records if getattr(r, "event", "") == "story_delivery"]
    assert (event["operation_id"], event["user_id"], event["game_id"]) == ("op-a", 20, 11)
    assert event["total_tokens"] == 5 and event["outcome"] == ("failure" if close else "success")
    assert "delivery_id" not in event and story["model_calls"] == 0 and story.get("total_tokens") is None


def test_raw_stream_consumed_in_its_original_delivery_is_counted_once(caplog, raw_stream_client):
    @observe_story_delivery("round")
    def generate():
        assert len(list(raw_stream_client.stream("system", "story"))) == 2
        return "正文"

    with _capture_model_events(caplog), request_context(RequestContext("req", "op")), caplog.at_level(logging.INFO):
        generate()
    event, = [r.model_event for r in caplog.records if hasattr(r, "model_event")]
    story, = [r.event_data for r in caplog.records if getattr(r, "event", "") == "story_delivery"]
    assert event["delivery_id"] == story["delivery_id"]
    assert story["model_calls"] == 1 and story["total_tokens"] == 5
