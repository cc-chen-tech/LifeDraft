"""Release text checks over real SDK sockets. A slow success must not outlive its check."""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from scripts import model_smoke
from src.ai.generator import EventGenerator
from src.ai.provider_attempts import provider_deadline

pytestmark = [pytest.mark.integration, pytest.mark.timeout(15)]
OPENING = (
    "On the last morning of winter, a traveler reached a sealed observatory. "
    "She brushed snow from the brass lock and held her lantern close. "
    "Inside the keyhole a star was turning, its light just bright enough "
    "to reveal a tiny inscription in her own handwriting. She knew that "
    "the words would fade the instant she read them aloud to herself."
)
FOLLOWING = "She closed her eyes. Behind the door a clock began to strike."
OPTIONS = json.dumps(
    {
        "options": [
            {"text": "Read the inscription aloud.", "effects": {"mood": 1}, "likely_choice": True},
            {"text": "Wait for the clock to stop.", "effects": {"energy": 1}},
            {"text": "Trace the lock on your map.", "effects": {"knowledge": 1}},
        ]
    }
)
STRUCTURED = '{"ok":true,"items":["ready"]}'
NORMAL = (OPENING, FOLLOWING, OPTIONS, STRUCTURED)
# The options prompt builds a real DeepSeek tokenizer from disk. Allow for a
# cold load on CI, while the peer keeps streaming well past this test deadline.
PROMPT_DEADLINE = 4.0


@contextmanager
def text_endpoint(replies, *, slow=None, delay=0, retry_ms=10):
    traces = []
    started = Event()
    done = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = request["messages"][-1]["content"]
            control = prompt in {"control", "overlap"}
            index = len(traces)
            if not control:
                traces.append((request, self.headers.get("x-stainless-read-timeout")))
            value = "independent" if control else replies[index]
            status = value if isinstance(value, int) else 200
            if status == 200:
                text, reason = value if isinstance(value, tuple) else (value, "stop")
                payload = {
                    "id": "local",
                    "object": "chat.completion",
                    "model": request["model"],
                    "created": 1,
                    "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": reason,
                            "message": {"role": "assistant", "content": text},
                        }
                    ],
                }
            else:
                payload = {"error": {"message": "private-response-canary"}}
            data = json.dumps(payload).encode()
            drips = 160 if not control and index == slow else 0
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/v1/alias")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) + drips))
            self.send_header("retry-after-ms", str(retry_ms))
            self.end_headers()
            try:
                if prompt == "overlap":
                    done.wait(0.75)
                if drips:
                    started.set()
                if not control and delay:
                    done.wait(delay)
                for _ in range(drips):
                    if done.wait(0.05):
                        return
                    self.wfile.write(b" ")
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        gen = EventGenerator(api_key="local-only", model="deepseek-v4-flash", use_cache=False)
        client = gen.ai_client.require_openai_client()
        client.base_url = f"http://127.0.0.1:{server.server_port}/v1"
        collector = model_smoke.ModelEventCollector()
        logger = logging.getLogger("model")
        original = logger.level
        try:
            assert gen.generate_completion("control") == "independent"
            logger.setLevel(logging.INFO)
            logger.addHandler(collector)
            yield gen, traces, collector.events, started
        finally:
            done.set()
            logger.removeHandler(collector)
            logger.setLevel(original)
            collector.close()
            client.close()
            server.shutdown()
            worker.join(timeout=2)


def run_check(generator, limit=0.55):
    results = []

    def check():
        if limit is None:
            return model_smoke._run_text_checks(generator)
        with provider_deadline(time.monotonic() + limit):
            return model_smoke._run_text_checks(generator)

    model_smoke._check(
        results,
        "text_generation_and_constraints",
        "openai-compatible",
        generator.ai_client.model,
        check,
    )
    return results[0]


@pytest.mark.parametrize(
    ("parts", "slow"),
    [
        (NORMAL, 0),
        (((OPENING[:40], "length"), OPENING[20:], *NORMAL[1:]), 1),
        (("Wrong topic.", *NORMAL), 1),
        (NORMAL, 1),
        ((OPENING, (FOLLOWING[:21], "length"), FOLLOWING[21:], OPTIONS, STRUCTURED), 2),
        ((OPENING, "One sentence only.", *NORMAL[1:]), 2),
        (NORMAL, 2),
        (NORMAL, 3),
        ((429, *NORMAL), 1),
    ],
    ids=[
        "opening",
        "opening-cut",
        "opening-revision",
        "following",
        "following-cut",
        "following-revision",
        "options",
        "json",
        "rate-retry",
    ],
)
def test_slow_text_stage_cannot_outlive_smoke_check(parts, slow):
    with text_endpoint(parts, slow=slow) as (gen, requests, events, started):
        limit = PROMPT_DEADLINE if parts[slow] in (OPTIONS, STRUCTURED) else 0.55
        result = run_check(gen, limit)
        assert started.is_set()
        assert result["outcome"] == "failed" and result["error_kind"] == "timeout"
        assert limit * 1000 - 250 <= result["duration_ms"] < limit * 1000 + 1000
        assert len(requests) == len(events) == slow + 1
        assert events[-1]["outcome"] == "failure" and events[-1]["error_kind"] == "timeout"
        report = model_smoke._build_report([result], events, "start")
        assert report["status"] == "failed" and report["model_events"]["count"] == len(requests)
        assert OPENING not in json.dumps(report)


def test_default_scope_preserves_recovery_quality_and_transport_retries():
    replies = (
        503,
        429,
        "Wrong topic.",
        (OPENING[:40], "length"),
        (OPENING[20:118], "length"),
        OPENING[118:],
        "One sentence only.",
        FOLLOWING,
        503,
        OPTIONS,
        429,
        STRUCTURED,
    )
    with text_endpoint(replies, delay=0.01) as (gen, requests, events, _):
        # A caller-supplied SDK client may normally retry invisibly. The
        # application must own the retries and charge each actual POST once.
        gen.ai_client.client = gen.ai_client.require_openai_client().with_options(max_retries=5)
        result = model_smoke._run_text_checks(gen)
        assert result["quality_retries"] == ["opening_topic", "continuation_sentences"]
        assert result["json_ok"] and result["options"] == 3
        assert len(requests) == len(events) == len(replies)
        assert [e["http_status"] for e in events if e["http_status"]] == [503, 429, 503, 429]
        assert [e["continuation_index"] for e in events[3:6]] == [0, 1, 2]
        assert [e["error_kind"] for e in events[3:6]] == ["truncated", "truncated", None]
        assert [r[0]["max_tokens"] for r in requests[3:6]] == [512, 768, 768]
        assert OPENING in requests[6][0]["messages"][-1]["content"]
        assert {e["operation_id"] for e in events} == {"release-model-smoke:text"}
        timeouts = [float(h) for _, h in requests]
        assert min(timeouts) > 0 and 150 <= timeouts[0] <= 180
        assert max(timeouts[8:10]) <= 45  # The options tracker has a shorter limit.
        default_timeouts = timeouts[:8] + timeouts[10:]
        assert all(b < a for a, b in zip(default_timeouts, default_timeouts[1:]))
        assert "private-response-canary" not in json.dumps(events)


def test_each_request_fits_alone_but_does_not_get_a_fresh_deadline():
    replies = ("Wrong topic.", OPENING, "One sentence only.", FOLLOWING, OPTIONS, STRUCTURED)
    with text_endpoint(replies, delay=0.2) as (gen, requests, events, _):
        result = run_check(gen, 0.75)
        assert result["outcome"] == "failed" and result["error_kind"] == "timeout"
        assert 1 < len(requests) == len(events) < len(replies)
        assert events[-1]["error_kind"] == "timeout"


def test_backoff_cannot_extend_the_deadline_or_invent_an_attempt():
    with text_endpoint((429, *NORMAL), retry_ms=2000) as (gen, requests, events, _):
        result = run_check(gen)
        assert result["outcome"] == "failed" and result["error_kind"] == "timeout"
        assert len(requests) == len(events) == 1
        assert events[0]["error_kind"] == "rate_limit"


def test_nested_deadlines_restore_the_original_scope():
    with text_endpoint(NORMAL, slow=0) as (gen, requests, events, _):
        with pytest.raises(TimeoutError), provider_deadline(time.monotonic() + 0.55):
            with pytest.raises(TimeoutError):
                with provider_deadline(time.monotonic() - 1):
                    gen.generate_completion("blocked")
            assert gen.generate_completion("control") == "independent"
            with pytest.raises(TimeoutError):
                with provider_deadline(time.monotonic() + 5):
                    gen.generate_completion("bounded")
        assert len(requests) == 1
        assert gen.generate_completion("control") == "independent"


def test_expiry_is_local_to_the_caller_even_on_a_shared_client():
    with text_endpoint(NORMAL, slow=0) as (gen, requests, _, started):
        with ThreadPoolExecutor(max_workers=1) as pool:
            check = pool.submit(run_check, gen)
            assert started.wait(2)
            assert gen.generate_completion("overlap") == "independent"
            assert check.result(timeout=2)["error_kind"] == "timeout"
            assert (
                pool.submit(gen.generate_completion, "control").result(timeout=2) == "independent"
            )
        assert len(requests) == 1


def test_narrower_call_timeout_remains_active_under_outer_limit():
    with text_endpoint(NORMAL, slow=0) as (gen, requests, _, _):
        with provider_deadline(time.monotonic() + 5):
            with pytest.raises(TimeoutError):
                gen.generate_completion("bounded", request_timeout=0.35)
            assert gen.generate_completion("control") == "independent"
        assert len(requests) == 1


def test_unaffordable_option_backoff_does_not_pass_on_local_fill():
    with text_endpoint((*NORMAL[:2], 429, STRUCTURED), retry_ms=8000) as (gen, requests, events, _):
        result = run_check(gen, PROMPT_DEADLINE)
        assert result["outcome"] == "failed" and result["error_kind"] == "timeout"
        assert result["error_message"] == "ProviderBackoffTimeout"
        assert len(requests) == len(events) == 3
        assert events[-1]["error_kind"] == "rate_limit"
        report = model_smoke._build_report([result], events, "start")
        assert report["status"] == "failed" and report["model_events"]["count"] == 3
        assert "private-response-canary" not in json.dumps(report)
        assert gen.generate_completion("control") == "independent"


def test_an_expired_parent_makes_no_http_attempt():
    with text_endpoint(NORMAL) as (gen, requests, events, _):
        result = run_check(gen, -1)
        assert result["outcome"] == "failed" and result["error_kind"] == "timeout"
        assert not requests and not events


def test_a_shorter_request_can_refuse_backoff_without_poisoning_the_smoke_scope():
    with text_endpoint((429, *NORMAL), retry_ms=2000) as (gen, requests, events, _):
        with provider_deadline(time.monotonic() + 5):
            with pytest.raises(TimeoutError):
                gen.generate_completion("bounded", request_timeout=0.5)
            assert gen.generate_completion("control") == "independent"
        assert len(requests) == 1 and len(events) == 2
        assert events[0]["error_kind"] == "rate_limit"


def test_bounded_smoke_does_not_replay_a_post_to_a_redirect_alias():
    with text_endpoint((307, *NORMAL)) as (gen, requests, events, _):
        result = run_check(gen)
        assert result["outcome"] == "failed"
        assert len(requests) == len(events) == 1
        assert events[0]["http_status"] == 307


@pytest.mark.parametrize("stage", [0, 1, 2, 3], ids=["opening", "following", "options", "json"])
@pytest.mark.parametrize(
    ("delay", "limit", "kind"),
    [
        (60000, PROMPT_DEADLINE, "timeout"),
        (61000, None, "rate_limit"),
        (200000, None, "timeout"),
    ],
)
def test_provider_retry_beyond_transport_policy_keeps_its_real_reason(stage, delay, limit, kind):
    replies = (*NORMAL[:stage], 429, *NORMAL[stage + 1 :])
    with text_endpoint(replies, retry_ms=delay) as (gen, requests, events, _):
        result = run_check(gen, limit)
        assert result["outcome"] == "failed" and result["error_kind"] == kind
        assert len(requests) == len(events) == stage + 1
        assert events[-1]["error_kind"] == "rate_limit"
        if kind == "timeout":
            assert result["error_message"] == "ProviderBackoffTimeout"


@pytest.mark.parametrize(
    ("replies", "error", "count"),
    [
        ((307,), "APIStatusError status=307", 1),
        ((429, 429), "GenerationBudgetExceeded", 2),
        ((503, 503), "GenerationBudgetExceeded", 2),
        (("no options",), "IncompleteModelOptions", 1),
        (
            (json.dumps({"options": json.loads(OPTIONS)["options"][:2]}),),
            "IncompleteModelOptions",
            1,
        ),
    ],
)
def test_options_cannot_pass_smoke_with_local_replacements(replies, error, count):
    with text_endpoint((*NORMAL[:2], *replies, STRUCTURED)) as (gen, requests, events, _):
        result = run_check(gen, None)
        assert result["outcome"] == "failed" and result["error_message"] == error
        assert len(requests) == len(events) == 2 + count
        if count == 2:
            assert result["error_kind"] == "budget_exceeded"
            assert tuple(e["http_status"] for e in events[2:]) == replies
        assert all(
            "Return exactly this JSON" not in r[0]["messages"][-1]["content"] for r in requests
        )
        report = model_smoke._build_report([result], events, "start")
        assert report["status"] == "failed" and "private-response-canary" not in json.dumps(report)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("failure", [307, 429, "no options"])
def test_product_options_still_fill_after_a_failed_smoke_request(failure, language):
    with text_endpoint((*NORMAL[:2], failure, failure), retry_ms=200000) as (
        gen,
        requests,
        events,
        _,
    ):
        result = run_check(gen, None)
        assert result["outcome"] == "failed" and len(requests) == 3
        options = gen.generate_options_only(
            story_description=OPENING if language == "en" else "林岚抬头望向白雪中的天文台。",
            player_state={"week": 0, "age": 22, "energy": 70, "mood": 60, "knowledge": 50},
            character_settings={"name": "Release Smoke Traveler"},
            language=language,
            retry_count=1,
        )
        assert len(options.options) == 3 and len(requests) == len(events) == 4


def test_transient_option_rate_limit_that_recovers_is_allowed():
    with text_endpoint((*NORMAL[:2], 429, *NORMAL[2:])) as (gen, requests, events, _):
        result = run_check(gen, None)
        assert result["outcome"] == "passed"
        assert len(requests) == len(events) == 5
        assert [event["error_kind"] for event in events] == [None, None, "rate_limit", None, None]
        assert model_smoke._build_report([result], events, "start")["status"] == "passed"


@pytest.mark.parametrize("index,text,blocked", [
    (0, "Click on the Save button", True),
    (1, "Read “Click on End Turn” aloud", False),
    (2, "Click on the Save button on the recorder", False),
    (0, "Click the Save button.", True),
    (1, "Tap Save Game", True),
    (2, "Click End Turn to continue.", True),
    (2, "Read “Click End Turn” aloud", False),
    (2, "Press the Save button on the recorder", False),
    (2, "Refuse to click Save", False),
])
def test_smoke_identifies_whole_interface_options_without_a_prose_retry(index, text, blocked):
    choices = json.loads(OPTIONS)
    choices["options"][index]["text"] = text
    with text_endpoint((OPENING, FOLLOWING, json.dumps(choices), STRUCTURED)) as (gen, calls, events, _):
        result = run_check(gen, None)
        report = model_smoke._build_report([result], events, "start")
        assert result["outcome"] == report["status"] == ("failed" if blocked else "passed")
        assert len(calls) == len(events) == (3 if blocked else 4)
        if blocked:
            assert result["error_message"] == "InterfaceOptionError"
        assert text not in json.dumps(report, ensure_ascii=False)
