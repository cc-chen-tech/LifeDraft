"""Delivery metrics through the real SDK, loopback HTTP and SQLite commits."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import threading
import time
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import openai
import pytest

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import _create_owned_fixture
from src.ai.generator import EventGenerator
from src.api.routers.gameplay.sse_helpers import _run_event_generation_operation
from src.api.services.event_generation_operation import EventGenerationKey
from src.api.session_store import GameLoopSession
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_delivery_fixture import capture_delivery
from src.observability.diagnostics import diagnostic_context

delivered = pytest.fixture(capture_delivery)

pytestmark = pytest.mark.integration

STORY = (
    "于谦推开北城门的木窗，重新展开那幅旧舆图。云层压得很低，巷口响起急促的脚步声。"
    "边地来的信使把封好的文书交给他。粮道记载与亲眼所见不一致，他决心亲自查证。\n\n"
    "他又把粮道细细描了一遍，抬头望向远处的关山，刚才的疑惑渐渐有了头绪。"
)
JUDGE = '{"issues":[],"should_retry":false}'
OPTIONS = json.dumps(
    {
        "options": [
            {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
            {"text": "持剑下楼查看", "effects": {"energy": -1}},
            {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
        ]
    },
    ensure_ascii=False,
)
MODEL = "deepseek-v4-flash"


@pytest.fixture
def game(db_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    config = {
        "daily_recommended_prefetch": False,
        "daily_world_projection_v1": False,
        "soft_narrative_lengths": True,
        "unified_narrative_budgets": False,
        "constraint_harness": True,
        "model_fallback": False,
    }
    previous = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=db_engine)
    seed = random.getstate()
    random.seed(334)
    for name, value in config.items():
        set_feature(name, value)
    try:
        yield db_engine
    finally:
        random.setstate(seed)
        reset_features()
        SessionLocal.configure(bind=previous)
        db_engine.dispose()


@contextmanager
def origin(
    *replies: str | tuple[str, str] | int,
    quality: str = "expert",
    delay_reply: tuple[int, float] = (1, 0.2),
    day: int | None = 1,
    language: str = "zh",
    timeouts: list[float] | None = None,
    usage_rows: list[dict[str, Any]] | None = None,
) -> Iterator[tuple[Any, int, int, list[str]]]:
    requests: list[str] = []
    tape = deque(replies)

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body["model"])
            if not tape:
                self.send_error(400)
                return
            part = tape.popleft()
            if timeouts is not None:
                timeouts.append(float(self.headers.get("x-stainless-read-timeout", "inf")))
                if len(timeouts) == delay_reply[0]:
                    time.sleep(delay_reply[1])
            if isinstance(part, int):
                self.send_response(part)
                self.send_header("retry-after-ms", "1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            text, reason = part if isinstance(part, tuple) else (part, "stop")
            output = json.dumps(
                {
                    "model": body["model"],
                    "id": "test",
                    "object": "chat.completion",
                    "created": 1,
                    "usage": (
                        usage_rows[len(requests) - 1]
                        if usage_rows is not None
                        else {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11}
                    ),
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": reason,
                            "message": {"role": "assistant", "content": text},
                        }
                    ],
                }
            ).encode()
            content_type = "application/json"
            if body.get("stream"):
                chunk = json.loads(output)
                chunk["object"] = "chat.completion.chunk"
                choice = chunk["choices"][0]
                choice["delta"] = choice.pop("message")
                content_type = "text/event-stream"
                output = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

    user, game_id = _create_owned_fixture(language=language, constraint_level=quality)
    name = "于谦" if language == "zh" else "Mara"
    state = PlayerState.from_dict(
        dict(
            player_name=name,
            age=25,
            timeline_version=2 if day is not None else None,
            life_vision="核实边关情况" if language == "zh" else "Inspect the border",
            character_settings={
                "name": name,
                "era": {
                    "year": 1421, "era_description": "明永乐十九年" if language == "zh" else "1421"
                },
                "age": {"age": 25},
                "relationships": {"key_people": []},
            },
            timeline=(
                build_daily_timeline(start_date="1421-04-10", day_index=day)
                if day is not None else None
            ),
        )
    )
    db = get_game_db()
    assert db.save_game_progress(game_id, state)
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        with openai.OpenAI(
            api_key="testing", base_url=f"http://127.0.0.1:{server.server_port}/v1", max_retries=0
        ) as client:
            generator = EventGenerator(
                api_key="testing", model=MODEL, use_cache=False, quality_level=quality
            )
            generator.ai_client.require_openai_client().close()
            generator.ai_client.client = client
            loop = GameLoop(language=language, ai_generator=generator, quality_level=quality)
            loop.load_game(snapshot(game_id, user))
            loop.game_id = game_id
            try:
                yield loop, game_id, user, requests
                assert not tape
            finally:
                loop.shutdown()
                server.shutdown()
                thread.join(timeout=2)


def snapshot(game_id: int, user: int) -> dict[str, Any]:
    saved = get_game_db().load_saved_game(game_id, user)
    assert saved is not None
    return saved


def generate(loop: Any, game_id: int, user: int, mode: str = "generate_missing") -> Any:
    session = GameLoopSession(loop, game_id, user)
    key = EventGenerationKey(
        game_id=game_id,
        week=0,
        round_number=loop.player_state.timeline["day_index"],
        stage="daily",
        resolved_mode=mode,
    )
    op, started = session.event_generation.get_or_create_for_slot(key)
    assert started
    with diagnostic_context(request_id="untrusted-header", user_id=user, game_id=game_id):
        _run_event_generation_operation(op, loop, game_id, session)
    return op.snapshot_after(-1)


def row(sink: io.StringIO) -> dict[str, Any]:
    text = sink.getvalue()
    for secret in (
        "于谦",
        "旧舆图",
        "private",
        "game_id",
        "user_id",
        "request_id",
        "operation_id",
        "untrusted-header",
        "exception",
        "event_id",
        "attempt_id",
    ):
        assert secret not in text
    lines = text.splitlines()
    assert len(lines) == 1
    data: dict[str, Any] = json.loads(lines[0])
    assert data["event"] == "story_delivery"
    return data


@pytest.mark.parametrize("case", ["complete", "missing", "cache", "total", "boolean", "fraction"])
def test_delivery_accounts_only_for_consistent_per_call_usage(
    game: Any, delivered: io.StringIO, case: str, tmp_path: Path
) -> None:
    from tests.test_story_delivery_report import RATE, prices, run

    sample = {
        "prompt_tokens": 8,
        "completion_tokens": 3,
        "total_tokens": 11,
        "prompt_cache_hit_tokens": 2,
        "prompt_cache_miss_tokens": 6,
    }
    usage: list[dict[str, Any]] = [sample.copy() for _ in range(3)]
    if case == "missing":
        del usage[1]["prompt_cache_miss_tokens"]
    elif case == "cache":
        # Offsetting per-call errors must not become a plausible bill in aggregate.
        usage[0]["prompt_cache_miss_tokens"] = 5
        usage[1]["prompt_cache_miss_tokens"] = 7
    elif case == "total":
        usage[0]["total_tokens"] = 10
        usage[1]["total_tokens"] = 12
    elif case == "boolean":
        usage[1]["prompt_cache_hit_tokens"] = True
        usage[1]["prompt_cache_miss_tokens"] = 7
    elif case == "fraction":
        usage[1]["prompt_cache_hit_tokens"] = 2.5
    with origin(STORY, JUDGE, OPTIONS, usage_rows=usage) as (loop, game_id, user, calls):
        assert generate(loop, game_id, user).status == "completed"
        assert len(calls) == 3
        event = row(delivered)
        assert event["known_tokens"] == (11 if case == "total" else 33)
        assert event["usage_calls"] == (1 if case == "total" else 3)
        assert event["uncached_prompt_tokens"] == (18 if case == "complete" else None)
        assert event["cached_prompt_tokens"] == (6 if case in {"complete", "missing"} else None)
    rate = RATE | {"start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}
    result = run(event, args=prices(tmp_path, rate))
    reported = result["deliveries"][0]["usage"]
    assert reported["total_tokens"] == (None if case == "total" else 33)
    assert reported["tokens_per_success"] == (None if case == "total" else 33)
    cost = reported["cost_per_success"]
    assert cost == (0.000075 if case == "complete" else None)


@pytest.mark.parametrize("refused", [False, True])
def test_one_terminal_event_after_snapshot_commit_or_rejection(
    game: Any, delivered: io.StringIO, refused: bool
) -> None:
    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        if refused:
            with game.begin() as db:
                db.exec_driver_sql(
                    "CREATE TRIGGER refuse BEFORE INSERT ON game_states "
                    "WHEN json_extract(NEW.state_json, '$.current_event_data') IS NOT NULL "
                    "BEGIN SELECT RAISE(FAIL, 'private'); END"
                )
        result = generate(loop, game_id, user)
        assert len(calls) == 3
        assert result.status == ("failed" if refused else "completed")
        saved = snapshot(game_id, user)
        assert (saved["current_event_data"] is None) == refused
        event = row(delivered)
        assert event["outcome"] == ("failed" if refused else "delivered")
        assert event["entry"] == "daily"
        assert event["model"] == MODEL
        assert event["quality_level"] == "expert"
        assert event["language"] == "zh"
        assert event["duration_ms"] > 0
        assert event["calls"] == 3
        assert event["known_tokens"] == 33
        assert event["usage_calls"] == 3
        assert event["prose_calls"] == event["validation_calls"] == event["option_calls"] == 1
        assert event["body_source"] == "model"
        assert event["first_retained"] is True
        assert event["option_fallback"] is False
        assert event["rewrites"] == event["repairs"] == event["continuations"] == 0


@pytest.mark.parametrize("case", ["cut", "overlength", "option", "missing_options"])
def test_repairs_continuations_and_option_fills_are_counted_separately(
    game: Any, delivered: io.StringIO, case: str
) -> None:
    parts: list[str | tuple[str, str]] = [STORY, JUDGE, OPTIONS]
    if case == "cut":
        parts[:1] = [(STORY[:30], "length"), STORY[30:]]
    if case == "overlength":
        parts.insert(0, STORY * 28)
    if case in ("option", "missing_options"):
        parts.insert(2, '{"options":[]}')
    if case == "missing_options":
        parts[3] = '{"options":[]}'
    with origin(*parts) as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        assert result.status == "completed"
        assert result.result.event_description == STORY
        assert len(calls) == 4
        event = row(delivered)
        assert event["body_source"] == "model"
        assert event["calls"] == 4 and event["known_tokens"] == 44
        assert event["first_retained"] == (case in ("option", "missing_options"))
        assert event["truncated"] == (case == "cut")
        assert event["continuations"] == int(case == "cut")
        assert event["overlength"] == (case == "overlength")
        assert event["repairs"] == int(case == "overlength")
        assert event["rewrites"] == 0
        assert event["option_calls"] == (2 if case in ("option", "missing_options") else 1)
        assert event["option_fallback"] == (case == "missing_options")
        assert event["option_repaired"] == (case in ("option", "missing_options"))


@pytest.mark.parametrize(
    ("refusals", "rewrites"),
    [(("", ""), 2), ((503, 503), 0)],
)
def test_failed_revision_still_counts_once_per_candidate(
    game: Any, delivered: io.StringIO, refusals: tuple[str | int, ...], rewrites: int
) -> None:
    # First an oversized draft. Its compression returns no narrative. An empty
    # replacement triggers a second rewrite, whereas HTTP retries stay one repair.
    with origin(STORY * 28, *refusals, STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        assert result.status == "completed" and result.result.event_description == STORY
        event = row(delivered)
        assert event["calls"] == len(calls) == len(refusals) + 4
        assert event["repairs"] == 1 and event["rewrites"] == rewrites


def test_exhausted_transport_does_not_turn_a_repair_into_a_new_draft(
    game: Any, delivered: io.StringIO
) -> None:
    # The oversize draft cannot be delivered. The first repair exhausted
    # its HTTP attempts. Asking for another draft would bypass backoff.
    with origin(STORY * 28, 503, 503, 503) as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        event = row(delivered)
        assert result.status == event["outcome"] == "failed"
        assert event["calls"] == event["prose_calls"] == len(calls) == 4
        assert event["repairs"] == 1 and event["rewrites"] == 0
        assert not snapshot(game_id, user).get("current_event_data")


def test_rewrite_refused_before_http_never_inflates_revision_count(
    game: Any, delivered: io.StringIO
) -> None:
    # Three attempts to obtain a draft and two more for the repair spend all
    # five expert prose calls. A fresh candidate cannot reach the provider.
    with origin(503, 503, STORY * 28, 503, "") as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        assert result.status == "failed"
        event = row(delivered)
        assert event["calls"] == event["prose_calls"] == len(calls) == 5
        assert event["repairs"] == 1 and event["rewrites"] == 0


def test_repeated_prefetch_claims_do_not_inflate_player_or_generation_totals(
    game: Any, delivered: io.StringIO
) -> None:
    from src.ai.models import GameEvent
    from src.database.models import DailyRecommendedPrefetch
    from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        source = GameEvent(
            event_description="于谦正沿山路前往城楼。",
            event_id="source",
            revision=1,
            story_date="1421-04-11",
            options=json.loads(OPTIONS.replace("打开城门查看道路", "沿山路走向城楼"))["options"],
        )
        loop.current_event = source
        loop.player_state.current_event_data = source.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        set_feature("daily_recommended_prefetch", True)
        set_feature("daily_recommended_tts_prefetch", False)
        jobs: list[Any] = []
        task_id = ensure_daily_recommended_prefetch(
            game_id=game_id,
            game_loop=loop,
            user_id=user,
            submitter=jobs.append,
        )
        assert task_id and len(jobs) == 1
        # The story is still generated but no optional media work is scheduled.
        set_feature("daily_recommended_prefetch", False)
        jobs[0]()
        jobs[0]()
        assert len(calls) == 3
        with SessionLocal() as db:
            task = db.get(DailyRecommendedPrefetch, task_id)
            assert task is not None and task.status == "story_ready"
        event = row(delivered)
        assert event["entry"] == "prefetch"
        assert event["outcome"] == "ready"
        assert event["calls"] == 3 and event["first_retained"] is True
        assert snapshot(game_id, user)["current_event_data"] == source.model_dump()


def test_safe_opening_fallback_is_not_an_options_repair(game: Any, delivered: io.StringIO) -> None:
    clash = STORY.replace("木窗", "笔记本电脑")
    with origin(clash, clash, quality="fast", day=0) as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        assert result.status == "completed" and len(calls) == 2
        assert result.result.delivery_notice.code == "SAFE_FIRST_DAY_FALLBACK"
        event = row(delivered)
        assert event["entry"] == "first_day"
        assert event["quality_level"] == "fast"
        assert event["body_source"] == "template"
        assert event["first_retained"] is False
        assert event["option_calls"] == 0


@pytest.mark.parametrize("stream", [False, True])
def test_subscribers_have_independent_waits_without_counting_cache_reads_as_jobs(
    game: Any, delivered: io.StringIO, client: Any, stream: bool
) -> None:
    from scripts.story_delivery_report import report
    from src.api.deps import create_token
    from src.api.session_store import session_store

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            headers = {"Authorization": f"Bearer {create_token(user)}", "X-Request-ID": "private"}
            path = f"/api/games/{game_id}/event"
            for _ in range(2):
                response = (
                    client.get(path, headers=headers)
                    if stream
                    else client.post(path + "-sync", headers=headers)
                )
                assert response.status_code == 200
                assert STORY[:12] in response.text
            assert len(calls) == 3
            raw = delivered.getvalue()
            assert "private" not in raw and "user_id" not in raw and "于谦" not in raw
            records = [json.loads(line) for line in raw.splitlines()]
            jobs = [r for r in records if r["event"] == "story_delivery"]
            waits = [r for r in records if r["event"] == "story_wait"]
            assert len(jobs) == 1 and jobs[0]["calls"] == 3
            assert [w["source"] for w in waits] == ["generated", "existing"]
            assert all(w["transport"] == ("sse" if stream else "sync") for w in waits)
            assert all(w["outcome"] == "delivered" for w in waits)
            assert waits[0]["duration_ms"] >= jobs[0]["duration_ms"]
            assert jobs[0]["prompt_tokens"] == 24
            assert jobs[0]["completion_tokens"] == 9
            assert jobs[0]["cached_prompt_tokens"] is None
            summary = report(iter([io.BytesIO(raw.encode())]), None, None)
            assert summary["records"]["accepted"] == 3
            assert summary["deliveries"][0]["usage"]["tokens_per_success"] == 33
            assert {w["source"] for w in summary["subscriber_waits"]} == {"generated", "existing"}
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("stream", [False, True])
def test_regeneration_and_reconnections_only_report_verified_terminal_payloads(
    game: Any, delivered: io.StringIO, client: Any, stream: bool
) -> None:
    from src.ai.models import GameEvent
    from src.api.deps import create_token
    from src.api.session_store import session_store

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        previous = GameEvent(
            event_description="于谦正沿山路前往城楼。",
            event_id="source",
            revision=1,
            story_date="1421-04-11",
            options=json.loads(OPTIONS)["options"],
        )
        loop.current_event = previous
        loop.player_state.current_event_data = previous.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            headers = {"Authorization": f"Bearer {create_token(user)}"}
            replay = {**headers, "Last-Event-ID": "-1"}
            url = f"/api/games/{game_id}"
            first = (
                client.get(url + "/regenerate-stream", headers=headers)
                if stream
                else client.post(url + "/regenerate", headers=headers, json={"language": "zh"})
            )
            assert first.status_code == 200 and STORY[:12] in first.text
            assert "event: complete" in client.get(url + "/regenerate-stream", headers=replay).text
            assert "event: complete" in client.get(url + "/event", headers=replay).text
            newer = loop.player_state.model_copy(deep=True)
            newer.current_event_data["revision"] += 1
            assert get_game_db().save_game_progress(game_id, newer)
            assert client.get(url + "/event", headers=replay).status_code == 409
            assert client.post(url + "/event-sync", headers=headers).status_code == 409
            assert "event: error" in client.get(url + "/regenerate-stream", headers=replay).text
            assert len(calls) == 3
            records = [json.loads(line) for line in delivered.getvalue().splitlines()]
            (job,) = (r for r in records if r["event"] == "story_delivery")
            assert job["entry"] == "regeneration" and job["outcome"] == "delivered"
            waits = [r for r in records if r["event"] == "story_wait"]
            assert [(w["transport"], w["source"], w["outcome"]) for w in waits] == [
                ("sse" if stream else "sync", "generated", "delivered"),
                ("sse", "replayed", "delivered"),
                ("sse", "replayed", "delivered"),
                ("sse", "replayed", "failed"),
                ("sync", "existing", "failed"),
                ("sse", "replayed", "failed"),
            ]
        finally:
            session_store.remove(game_id, user)


def test_daily_regeneration_uses_distinct_terminal_scope(game: Any, delivered: io.StringIO) -> None:
    from src.ai.models import GameEvent
    from src.api.routers.gameplay.sse_helpers import _run_daily_regeneration_operation

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        previous = GameEvent(
            event_description="于谦正沿山路前往城楼。",
            event_id="source",
            revision=1,
            story_date="1421-04-11",
            options=json.loads(OPTIONS)["options"],
        )
        loop.current_event = previous
        loop.player_state.current_event_data = previous.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        session = GameLoopSession(loop, game_id, user)
        key = EventGenerationKey(
            game_id=game_id,
            week=0,
            round_number=1,
            stage="daily",
            resolved_mode="replace_current",
            base_event_id="source",
            base_revision=1,
        )
        op, start = session.event_generation.get_or_create_for_slot(key)
        assert start
        _run_daily_regeneration_operation(op, loop, game_id, session)
        assert op.status == "completed"
        assert len(calls) == 3
        assert snapshot(game_id, user)["current_event_data"]["revision"] == 2
        stats = row(delivered)
        assert stats["entry"] == "regeneration" and stats["outcome"] == "delivered"
        assert stats["calls"] == 3


@pytest.mark.parametrize("long_first,failed", [(False, False), (True, False), (True, True)])
def test_scheduled_prose_and_options_share_one_request_and_separate_budget(
    game: Any, delivered: io.StringIO, long_first: bool, failed: bool
) -> None:
    from src.game.scheduled_events import ScheduledEvent

    def scheduled(text: str) -> str:
        return json.dumps({"event_description": text, **json.loads(OPTIONS)}, ensure_ascii=False)

    replies: list[str | int] = [scheduled(STORY * 28)] if long_first else []
    replies.extend([503, 503, 503] if failed else [scheduled(STORY)])
    with origin(*replies) as (loop, game_id, user, calls):
        loop.player_state.scheduled_events = [
            ScheduledEvent(
                event_id="tower",
                description="查看城防",
                status="pending",
                scheduled_date="1421-04-11",
            ).to_dict()
        ]
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        result = generate(loop, game_id, user)
        event = row(delivered)
        assert event["entry"] == "scheduled"
        assert event["prose_calls"] == len(calls) == len(replies)
        assert event["option_calls"] == 0
        assert event["overlength"] is long_first
        assert event["rewrites"] == int(long_first)
        if failed:
            assert result.status == event["outcome"] == "failed"
            assert event["first_retained"] is None
        else:
            assert result.status == "completed"
            assert snapshot(game_id, user)["current_event_data"]["event_description"] == STORY
            assert event["body_source"] == "model"
            assert event["first_retained"] is not long_first


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("strict,transient", [(False, True), (True, True), (False, False)])
def test_fast_round_keeps_one_option_reply_across_transport_retries(
    game: Any, delivered: io.StringIO, protected: bool, strict: bool, transient: bool
) -> None:
    set_feature("protect_narrative_candidates", protected)
    set_feature("unified_narrative_budgets", strict)
    recover = transient and not strict
    replies: list[str | int] = [503 if transient else '{"options":[]}']
    if recover:
        replies.append(OPTIONS)
    with origin(STORY, *replies, quality="fast") as (loop, game_id, user, calls):
        result = generate(loop, game_id, user)
        saved = snapshot(game_id, user)["current_event_data"]
        assert saved["event_description"] == result.result.event_description == STORY
        assert [o["text"] for o in saved["options"]] == [o.text for o in result.result.options]
        record = row(delivered)
        assert record["calls"] == len(calls) == 1 + len(replies)
        assert record["first_retained"] is True and record["prose_calls"] == 1
        assert record["option_calls"] == len(replies)
        assert record["option_fallback"] is (not recover)


def test_resume_only_options_cross_threads_but_are_not_prose(
    game: Any, delivered: io.StringIO
) -> None:
    from src.ai.models import RecoverableGameEvent

    with origin(OPTIONS) as (loop, game_id, user, calls):
        event = RecoverableGameEvent(event_description=STORY, options=[], story_date="1421-04-11")
        loop.current_event = event
        loop.player_state.current_event_data = event.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        restored = generate(loop, game_id, user, mode="return_existing")
        assert restored.status == "completed" and len(calls) == 1
        record = row(delivered)
        assert record["entry"] == "resume_options"
        assert record["calls"] == record["option_calls"] == 1
        assert record["prose_calls"] == 0 and record["body_source"] == "existing"
        assert record["first_retained"] is None and record["option_fallback"] is False


def test_copied_context_background_and_parse_failures_do_not_pollute_provider_counts(
    game: Any, delivered: io.StringIO
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from src.observability.diagnostics import emit_diagnostic
    from src.observability.request_context import bind_current_context
    from src.observability.story_delivery import delivery_scope

    with origin("private", "not json", "unused") as (loop, _, _, calls):
        ai = loop.ai_generator.ai_client
        with delivery_scope(loop):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(bind_current_context(ai.call, "test", "background")).result(timeout=10)
            assert ai.call_json("test", "private") is None
            emit_diagnostic(
                "story_operation", phase="delivery", outcome="completed", persisted=True
            )
            ai.call("test", "postprocessing")
        assert len(calls) == 3
        event = row(delivered)
        assert event["calls"] == 1 and event["known_tokens"] == 11


def test_broken_aggregate_sink_cannot_reverse_a_commit(game: Any) -> None:
    class RefusingSink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise OSError("private")

    logger = logging.getLogger("story.delivery")
    level = logger.level
    sink = RefusingSink()
    logger.setLevel(logging.INFO)
    logger.addHandler(sink)
    try:
        with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
            result = generate(loop, game_id, user)
            assert result.status == "completed" and len(calls) == 3
            assert snapshot(game_id, user)["current_event_data"]["event_description"] == STORY
    finally:
        logger.removeHandler(sink)
        logger.setLevel(level)


def test_later_truncated_revision_does_not_erase_the_retained_first_draft(
    delivered: io.StringIO,
) -> None:
    import time

    from scripts.story_delivery_report import report
    from src.observability.diagnostics import emit_diagnostic
    from src.observability.model_telemetry import ModelCallContext, emit_model_call
    from src.observability.story_delivery import delivery_scope, model_phase

    context = ModelCallContext(
        "private", "private", "story", "generate", "provider", "openai-compatible", MODEL
    )
    with delivery_scope(None, "daily"), model_phase("prose"):
        emit_model_call(context, "success", time.monotonic(), finish_reason="stop")
        emit_diagnostic("story_candidate", phase="provider", outcome="passed", reason="initial")
        emit_model_call(context, "success", time.monotonic(), finish_reason="length")
        emit_model_call(
            context, "success", time.monotonic(), finish_reason="stop", continuation_index=1
        )
        emit_diagnostic("story_candidate", phase="provider", outcome="passed", reason="repair")
        emit_diagnostic(
            "story_fallback", phase="selection", outcome="accepted", reason="soft_warning"
        )
        emit_diagnostic("story_generation", phase="accepted", outcome="passed", first_retained=True)
        emit_diagnostic("story_operation", phase="delivery", outcome="completed", persisted=True)
    event = row(delivered)
    assert event["body_source"] == "retained"
    assert event["first_retained"] is True and event["continuations"] == 1
    (group,) = report(iter([io.BytesIO(delivered.getvalue().encode())]), None, None)["deliveries"]
    assert group["first_direct"]["rate"] == 0 and group["first_retained"]["rate"] == 1
    assert group["body_fallback"]["rate"] == 0 and group["option_fallback"]["rate"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "language,case",
    [
        ("zh", "direct"), ("zh", "oversize"), ("zh", "echo"), ("zh", "failed_repair"),
        ("en", "direct"), ("en", "fallback"), ("en", "invalid"),
    ],
)
async def test_opening_cache_and_regeneration_are_separate(
    game: Any, delivered: io.StringIO, language: str, case: str
) -> None:
    from config.settings import settings
    from scripts.story_delivery_report import report
    from src.api.routers import character
    from src.api.schemas import OpeningStoryRequest

    oversize = case in ("oversize", "failed_repair")
    failed = case in ("invalid", "failed_repair")
    req = OpeningStoryRequest(
        language=language,
        character_settings={"era": {"year": 1421}},
        player_name="于谦" if language == "zh" else "Mara",
        life_vision=f"private-{language}-{case}",
    )
    key = character._build_opening_story_cache_key(req)
    story = STORY if language == "zh" else "Mara turned the key and slowly opened the door."
    parts: list[str | tuple[str, str] | int] = [story * 30, story] if oversize else [story]
    if case == "echo":
        # A normal stop that only repeats the prefix still needs another continuation.
        parts = [(story[:30], "length"), story[:30], story[30:]]
    if case == "failed_repair":
        parts = [story * 30, 503, 503, 503]
    if case == "fallback":
        parts = []
    if case == "invalid":
        parts = ["Click End Turn to continue."]
    with origin(*parts) as (loop, _, _, calls):
        previous = settings.OPENAI_API_KEY, settings.OPENAI_MODEL, settings.OPENAI_BASE_URL
        settings.OPENAI_API_KEY, settings.OPENAI_MODEL = "testing", MODEL
        settings.OPENAI_BASE_URL = str(loop.ai_generator.ai_client.client.base_url)
        try:
            for _ in range(2):
                response = await character.generate_opening_story(req)
                frames = [frame async for frame in response.body_iterator]
                if failed:
                    assert "event: error" in frames[-1]
                    break
                assert "event: complete" in frames[-1]
        finally:
            settings.OPENAI_API_KEY, settings.OPENAI_MODEL, settings.OPENAI_BASE_URL = previous
            with character._cache_lock:
                character._opening_story_cache.pop(key, None)
        # A local outage answer is intentionally never the next caller's cache hit.
        attempts = 2 if case == "fallback" else len(parts)
        assert len(calls) == attempts
    raw = delivered.getvalue()
    assert not any(
        private in raw
        for private in ("private", "Mara", "于谦", "operation_id", "game_id", "request_id")
    )
    summary = report(iter([io.BytesIO(raw.encode())]), None, None)
    (job,) = summary["deliveries"]
    assert (
        job["entry"] == "opening"
        and job["quality_level"] == "expert"
        and job["language"] == language
    )
    assert job["usage"]["prose_calls"] == attempts
    assert job["repairs"] == int(oversize)
    assert job["continuations"] == (2 if case == "echo" else 0)
    if failed:
        assert job["failed"] == 1 and job["ready"] == 0
        assert summary["subscriber_waits"][0]["failed"] == 1
        return
    assert job["ready"] == (2 if case == "fallback" else 1) and job["delivered"] == 0
    assert job["body_fallback"]["rate"] == int(case == "fallback")
    assert job["overlength"]["rate"] == int(oversize)
    assert job["first_direct"]["rate"] == int(case == "direct")
    assert job["option_fallback"]["rate"] is None
    waits = summary["subscriber_waits"]
    assert sum(group["subscriptions"] for group in waits) == 2
    assert {s["source"] for s in waits} == (
        {"generated"} if case == "fallback" else {"existing", "generated"}
    )


@pytest.mark.parametrize(
    "whole_story,refuse,oversize",
    [(False, False, False), (True, False, False), (False, True, False), (True, False, True)],
)
@pytest.mark.parametrize("session_language", ["zh", "en"])
def test_edit_only_counts_committed_revisions_and_no_replay_jobs(
    game: Any, client: Any, delivered: io.StringIO, whole_story: bool, refuse: bool, oversize: bool,
    session_language: str,
) -> None:
    from scripts.story_delivery_report import report
    from src.ai.models import GameEvent
    from src.api.deps import create_token
    from src.api.session_store import session_store

    target = "他伫立着久久没有说话。"
    before = f"于谦登上城楼。\n\n{target}\n\n城外又传来一阵马蹄声。"
    after = before.replace(target, "他展开一张旧舆图。")
    parts = [after * 120, after, OPTIONS] if oversize else [after, OPTIONS]
    with origin(*parts, language=session_language) as (loop, game_id, user, calls):
        source = GameEvent(
            event_description=before,
            event_id="tower",
            revision=1,
            story_date="1421-04-11",
            options=json.loads(OPTIONS)["options"],
        )
        loop.current_event = source
        loop.player_state.current_event_data = source.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        if refuse:
            with game.begin() as db:
                db.exec_driver_sql(
                    "CREATE TRIGGER refuse BEFORE INSERT ON game_states "
                    "BEGIN SELECT RAISE(FAIL, 'private'); END"
                )
        session_store.put(game_id, loop, user_id=user, language=session_language)
        try:
            headers = {"Authorization": f"Bearer {create_token(user)}"}
            req = dict(
                full_story=before,
                segment_to_replace="" if whole_story else target,
                user_instruction="写他如何查看舆图。",
                event_id="tower",
                revision=1,
                request_id="private-edit",
            )
            if session_language == "en":
                req["language"] = "zh"  # Override the session for this edit only.
            path = f"/api/games/{game_id}/rewrite"
            result = client.post(path, headers=headers, json=req)
            assert (result.status_code == 200) != refuse
            assert snapshot(game_id, user)["current_event_data"]["event_description"] == (
                before if refuse else after
            )
            if not refuse:
                assert (
                    "event: complete"
                    in client.post(path + "-stream", headers=headers, json=req).text
                )
            assert len(calls) == len(parts)
            assert loop.language == session_language
        finally:
            session_store.remove(game_id, user)
    raw = delivered.getvalue()
    assert not any(
        private in raw
        for private in ("private", "舆图", "于谦", "operation_id", "game_id", "request_id")
    )
    summary = report(iter([io.BytesIO(raw.encode())]), None, None)
    (job,) = summary["deliveries"]
    assert job["entry"] == ("whole_edit" if whole_story else "selected_edit")
    assert job["delivered"] == int(not refuse) and job["failed"] == int(refuse)
    assert job["usage"]["prose_calls"] == 1 + int(oversize)
    assert job["usage"]["option_calls"] == 1
    assert job["repairs"] == int(oversize)
    assert job["overlength"]["rate"] == int(oversize)
    assert job["first_direct"]["denominator"] == int(not refuse)
    waits = summary["subscriber_waits"]
    assert job["language"] == "zh" and all(w["language"] == "zh" for w in waits)
    if refuse:
        assert len(waits) == waits[0]["failed"] == 1
    else:
        assert {s["source"] for s in waits} == {"generated", "replayed"}


_WEEKLY_EFFECTS = '{"mood":1,"knowledge":0,"energy":0}'
_WEEKLY_SUMMARY = (
    '{"summary":"守军巡查粮道。","fact_updates":[],"dynamic_facts":[],'
    '"facts":[],"event_concluded":true,"items":[],"characters":[],"landmarks":[]}'
)


@contextmanager
def choice_game(
    *parts: str | int, daily: bool = False, timeouts: list[float] | None = None,
    delay_reply: tuple[int, float] = (1, 0.2),
) -> Iterator[tuple[GameLoopSession, int, dict[str, str], list[str]]]:
    from src.ai.models import GameEvent
    from src.api.deps import create_token
    from src.api.session_store import session_store

    with origin(
        *parts, day=1 if daily else None, timeouts=timeouts, delay_reply=delay_reply
    ) as (loop, game_id, user, calls):
        event = GameEvent(
            event_description="于谦正沿山路前往城楼。", event_id="tower", revision=1,
            story_date="1421-04-11" if daily else "", options=json.loads(OPTIONS)["options"],
        )
        loop.current_event = event
        loop.player_state.current_event_data = event.model_dump()
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        session = session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            yield session, game_id, {"Authorization": f"Bearer {create_token(user)}"}, calls
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("daily, stream", [(True, True), (False, False)])
@pytest.mark.parametrize("retain", [0, 2])
def test_edit_option_fill_cannot_reinvent_removed_scene(
    game: Any, delivered: io.StringIO, client: Any, daily: bool, stream: bool, retain: int,
) -> None:
    from tests.story_edit_case import sse

    updated = "于谦独行，并无合作条款。"
    offers = [
        {"text": "查看脚下石阶", "effects": {"mood": 2}, "likely_choice": True},
        {"text": "放慢脚步辨认方向", "effects": {"energy": 1}},
    ][:retain]
    replies = [updated]
    if offers:
        replies.append(json.dumps({"options": offers}))
    replies.append("")
    with choice_game(*replies, daily=daily) as (session, game_id, headers, calls):
        source = session.game_loop.current_event
        request = dict(
            event_id=source.event_id, revision=source.revision, request_id="edit",
            full_story=source.event_description, user_instruction="改为独行。",
            segment_to_replace="正沿山路前往城楼" if stream else "",
        )
        url = f"/api/games/{game_id}/rewrite" + ("-stream" if stream else "")
        response = client.post(url, headers=headers, json=request)
        assert response.status_code == 200
        data = sse(response)[-1][1] if stream else response.json()
        event = data["event"]
        assert data["persisted"] and event["event_description"] == updated
        choices = event["options"]
        assert len({o["text"] for o in choices}) == 3
        for saved, offered in zip(choices, offers):
            assert saved["text"] == offered["text"] and saved["effects"] == offered["effects"]
        assert not {"细读合作条款", "请伙伴一起把关"}.intersection(o["text"] for o in choices)
        session.game_loop.load_game(snapshot(game_id, session.user_id))
        assert session.game_loop.current_event.model_dump() == event
        assert len(calls) == len(replies)
    records = map(json.loads, delivered.getvalue().splitlines())
    (job,) = (r for r in records if r["event"] == "story_delivery")
    assert job["option_fallback"] and job["prose_calls"] == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("custom", [False, True])
def test_weekly_choice_model_calls_include_both_awaited_workers_but_not_replays(
    game: Any, delivered: io.StringIO, client: Any, stream: bool, custom: bool
) -> None:
    from scripts.story_delivery_report import report

    action = "沿着城墙查看粮道。"
    route = "custom-choice" if custom else "choice"
    parts = ([_WEEKLY_EFFECTS] if custom else []) + [STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY]
    with choice_game(*parts) as (_, game_id, headers, calls):
        url = f"/api/games/{game_id}/{route}" + ("" if stream else "-sync")
        payload = {"custom_text": action} if custom else {"option_index": 0}
        first = client.post(url, headers=headers, json=payload)
        assert first.status_code == 200 and STORY[:12] in first.text
        if stream:
            headers = {**headers, "Last-Event-ID": "0"}
        replay = client.post(url, headers=headers, json=payload)
        assert replay.status_code == 200 and STORY[:12] in replay.text
        assert "event: story" not in replay.text
        assert len(calls) == len(parts)
        raw = delivered.getvalue()
        assert all(v not in raw for v in (STORY[:10], action, "于谦", "tower", "game_id", "user_id"))
        rows = [json.loads(line) for line in raw.splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        entry = "weekly_custom_choice" if custom else "weekly_choice"
        assert job["entry"] == entry and job["outcome"] == "delivered"
        assert job["calls"] == job["usage_calls"] == len(calls)
        assert job["known_tokens"] == 11 * len(calls)
        assert job["prose_calls"] == job["validation_calls"] == 1
        assert job["option_calls"] == 0 and job["option_fallback"] is None
        assert job["body_source"] == "model" and job["first_retained"] is True
        waits = [r for r in rows if r["event"] == "story_wait"]
        assert [w["source"] for w in waits] == ["generated", "replayed"]
        assert all(w["entry"] == entry and w["outcome"] == "delivered" for w in waits)
        assert all(w["transport"] == ("sse" if stream else "sync") for w in waits)
        result = report(iter([io.BytesIO(raw.encode())]), None, None)
        (group,) = result["deliveries"]
        assert group["entry"] == entry and group["first_direct"]["rate"] == 1
        assert group["option_fallback"]["rate"] is None
        assert group["usage"]["cost_per_success"] is None


@pytest.mark.parametrize("stream", [False, True])
def test_weekly_choice_save_refusal_counts_spend_without_a_delivery(
    game: Any, delivered: io.StringIO, client: Any, stream: bool
) -> None:
    with choice_game(STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY) as (_, game_id, headers, calls):
        with game.begin() as db:
            db.exec_driver_sql(
                "CREATE TRIGGER refuse BEFORE INSERT ON game_states "
                "BEGIN SELECT RAISE(FAIL, 'private'); END"
            )
        url = f"/api/games/{game_id}/choice" + ("" if stream else "-sync")
        response = client.post(url, headers=headers, json={"option_index": 0})
        assert response.status_code == 503 or "event: error" in response.text
        assert STORY[:12] not in response.text and len(calls) == 4
        assert "private" not in delivered.getvalue()
        rows = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        (wait,) = (r for r in rows if r["event"] == "story_wait")
        assert wait["outcome"] == job["outcome"] == "failed"
        assert job["calls"] == 4 and job["known_tokens"] == 44


@pytest.mark.parametrize("stream", [False, True])
def test_local_daily_settlement_never_counts_as_generated_weekly_prose(
    game: Any, delivered: io.StringIO, client: Any, stream: bool
) -> None:
    from src.services.entity_recognition_service import clear_entity_recognition_cache

    clear_entity_recognition_cache()
    with choice_game(*([_WEEKLY_SUMMARY] * 3), daily=True) as (session, game_id, headers, calls):
        url = f"/api/games/{game_id}/choice" + ("" if stream else "-sync")
        response = client.post(
            url, headers=headers, json={"option_index": 0, "event_id": "tower", "revision": 1}
        )
        assert response.status_code == 200 and "event: error" not in response.text
        session.game_loop._daily_postprocessor.shutdown(wait=True)
        assert len(calls) == 3
        assert delivered.getvalue() == ""


@pytest.mark.asyncio
async def test_shared_weekly_subscriber_checks_the_saved_version_after_story_frame(
    game: Any, delivered: io.StringIO
) -> None:
    from src.api.routers.gameplay.sse_helpers import stream_choice

    parts = ["雨" * 1600 + "。", STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY]
    with choice_game(*parts) as (session, game_id, _, calls):
        loop = session.game_loop
        owner = stream_choice(loop, 0, game_id, session)
        shared = stream_choice(loop, 0, game_id, session)
        # Both subscriptions capture the source before either worker starts.
        assert "preparing" in await anext(owner)
        assert "preparing" in await anext(shared)
        owner_frames = [frame async for frame in owner]
        assert "event: complete" in owner_frames[-1]
        async for frame in shared:
            if "event: story" in frame:
                break
        else:
            pytest.fail("Shared subscriber did not receive committed prose")
        assert loop.player_state is not None
        restored = loop.player_state.model_copy(deep=True)
        restored.resume_view = None
        assert get_game_db().save_game_progress(game_id, restored)
        terminal = [frame async for frame in shared]
        assert len(terminal) == 1 and "STALE_EVENT_REVISION" in terminal[0]
        rows = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        assert job["outcome"] == "delivered" and job["calls"] == len(calls) == 5
        assert job["prose_calls"] == 2 and job["repairs"] == 1
        assert job["overlength"] and not job["first_retained"]
        assert [(r["source"], r["outcome"]) for r in rows if r["event"] == "story_wait"] == [
            ("generated", "delivered"), ("shared", "failed")
        ]


@pytest.mark.asyncio
async def test_weekly_subscriber_timeout_has_one_terminal_while_worker_still_commits(
    game: Any, delivered: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.api.routers.gameplay import sse_helpers

    monkeypatch.setattr(sse_helpers, "HEARTBEAT_INTERVAL", 0.01)
    monkeypatch.setattr(sse_helpers, "SSE_STREAM_TIMEOUT", 0.03)
    with choice_game(STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY) as (session, game_id, _, calls):
        lock = sse_helpers._get_game_state_lock(game_id)
        with lock:
            stream = sse_helpers.stream_choice(session.game_loop, 0, game_id, session)
            frames = [frame async for frame in stream]
            assert sum("event: error" in frame for frame in frames) == 1
            assert "Timeout processing choice" in frames[-1] and not calls

        async def wait_for_commit() -> None:
            while not any(
                json.loads(line)["event"] == "story_delivery"
                for line in delivered.getvalue().splitlines()
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_commit(), timeout=10)
        rows = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        (wait,) = (r for r in rows if r["event"] == "story_wait")
        assert job["outcome"] == "delivered" and job["calls"] == len(calls) == 4
        assert wait["source"] == "unresolved" and wait["outcome"] == "timeout"


def test_effects_prose_and_parallel_extraction_share_the_weekly_deadline(
    game: Any, delivered: io.StringIO, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.ai.budgets import _DEADLINES

    monkeypatch.setitem(_DEADLINES, "expert", 20)
    timeouts: list[float] = []
    parts = [_WEEKLY_EFFECTS, STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY]
    with choice_game(*parts, timeouts=timeouts) as (_, game_id, headers, calls):
        response = client.post(
            f"/api/games/{game_id}/custom-choice-sync", headers=headers,
            json={"custom_text": "沿着城墙查看粮道。"},
        )
        assert response.status_code == 200 and STORY[:10] in response.text
        assert len(calls) == len(timeouts) == 5
        assert 0 < timeouts[0] <= 20
        assert all(0 < remaining <= timeouts[0] - 0.15 for remaining in timeouts[1:])
        rows = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        assert job["calls"] == job["usage_calls"] == 5
        assert job["duration_ms"] >= 200 and job["known_tokens"] == 55
        assert job["prose_calls"] == 1 and job["repairs"] == 0


@pytest.mark.parametrize(
    "family_retry,summary_retry,slow_family",
    [(False, False, False), (True, False, False), (False, True, False),
     (True, True, False), (False, False, True)],
)
def test_legacy_family_enrichment_does_not_spend_the_weekly_summary_attempts(
    game: Any, delivered: io.StringIO, client: Any, monkeypatch: pytest.MonkeyPatch,
    family_retry: bool, summary_retry: bool, slow_family: bool,
) -> None:
    from src.ai.budgets import _DEADLINES

    timeouts: list[float] = []
    if slow_family:
        monkeypatch.setitem(_DEADLINES, "expert", 3)
    text = "查明粮道受阻，告知守门卫兵。"
    parts: list[str | int] = [STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY]
    if family_retry:
        parts.append(503)
    parts.append(json.dumps({"members": [{"name": "于将军", "role": "父亲"}]}))
    if summary_retry:
        parts.append(503)
    parts.append(json.dumps({"summary": text, "bonus_effects": {"knowledge": 2}}))
    with choice_game(
        *parts, timeouts=timeouts if slow_family else None, delay_reply=(5, 0.8),
    ) as (session, game_id, headers, calls):
        state = session.game_loop.player_state
        assert state and state.character_settings
        state.current_round = state.rounds_per_week - 1
        state.round_history = [
            {"week": state.week, "round": i, "event_description": STORY, "summary": text,
             "choice": "进城", "story_continuation": STORY}
            for i in range(state.current_round)
        ]
        state.character_settings["family"] = {"family_members": ["父亲"]}
        assert get_game_db().save_game_progress(game_id, state)
        source = session.game_loop.current_event
        assert source is not None
        response = client.post(
            f"/api/games/{game_id}/choice-sync", headers=headers,
            json={"option_index": 0, "event_id": source.event_id, "revision": source.revision},
        )
        session.game_loop._daily_postprocessor.shutdown(wait=True)
        assert response.status_code == 200
        data = response.json()
        assert data["weekly_summary"] == text
        assert data["bonus_effects"]["knowledge"] == 2
        current = session.game_loop.player_state
        assert current and current.weekly_summaries[-1]["summary"] == text
        rows = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in rows if r["event"] == "story_delivery")
        # Background collection work is separate from the awaited choice.
        assert job["calls"] == len(parts) <= len(calls)
        assert job["usage_calls"] == (5 if slow_family else 6)
        if slow_family:
            assert 0 < timeouts[4] <= 0.3 < timeouts[5] < 2.8
        assert job["prose_calls"] == 1 and job["first_retained"]


def test_failed_weekly_postprocessing_has_bounded_spend_and_unknown_cost(
    game: Any, delivered: io.StringIO, client: Any
) -> None:
    from scripts.story_delivery_report import report

    # Two existing attempts for compression, one for independent analysis.
    with choice_game(STORY, JUDGE, 503, 503, 503) as (_, game_id, headers, calls):
        result = client.post(
            f"/api/games/{game_id}/choice-sync", headers=headers, json={"option_index": 0}
        )
        assert result.status_code == 200 and STORY[:10] in result.text
        assert len(calls) == 5
        stats = report(iter([io.BytesIO(delivered.getvalue().encode())]), None, None)
        (group,) = stats["deliveries"]
        assert group["first_direct"]["rate"] == 1 and group["repairs"] == 0
        usage = group["usage"]
        assert usage["prose_calls"] == usage["validation_calls"] == 1
        assert usage["calls"] == 5 and usage["usage_calls"] == 2 and usage["known_tokens"] == 22
        assert usage["total_tokens"] is None and usage["cost_per_success"] is None


@pytest.mark.parametrize(
    "mode", ["daily", "weekly", "daily_regenerate", "weekly_regenerate", "prefetch"]
)
def test_optional_person_and_main_story_share_a_deadline_and_one_terminal(
    game: Any, delivered: io.StringIO, client: Any, mode: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from src.ai.budgets import _DEADLINES
    from src.ai.models import GameEvent
    from src.api.deps import create_token
    from src.api.session_store import session_store
    from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch
    from tests.test_story_delivery_report import RATE, prices, run

    # Do not start an unrelated asynchronous illustration on legacy weekly saves.
    monkeypatch.setattr("src.api.routers.gameplay.sse_helpers._background_jobs_enabled", False)
    monkeypatch.setitem(_DEADLINES, "expert", 20)
    caplog.set_level(logging.INFO, logger="model")
    timeouts: list[float] = []
    usage = {
        "prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11,
        "prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 6,
    }
    # One parse error, one invalid schema, then a duplicate person that must not change the cast.
    replies = ["bad json", "{}", '{"name":"于谦","role":"参军"}', STORY, JUDGE, OPTIONS]
    daily = not mode.startswith("weekly")
    with origin(
        *replies, day=1 if daily else None, timeouts=timeouts, usage_rows=[usage] * len(replies)
    ) as (loop, game_id, user, calls):
        if mode.endswith("regenerate") or mode == "prefetch":
            source = GameEvent(
                event_description="于谦正沿山路前往城楼。", event_id="source", revision=1,
                story_date="1421-04-11" if daily else "",
                options=json.loads(OPTIONS.replace("打开城门查看道路", "沿山路走向城楼"))["options"],
            )
            loop.current_event = source
            loop.player_state.current_event_data = source.model_dump()
            assert get_game_db().save_game_progress(game_id, loop.player_state)
        if mode == "prefetch":
            set_feature("daily_recommended_prefetch", True)
            set_feature("daily_recommended_tts_prefetch", False)
            jobs: list[Any] = []
            ensure_daily_recommended_prefetch(
                game_id=game_id, game_loop=loop, user_id=user, submitter=jobs.append,
            )
            set_feature("daily_recommended_prefetch", False)
            random.seed(31)  # The real 8% draw is 0.012278.
            jobs[0]()
        else:
            session_store.put(game_id, loop, user_id=user, language="zh")
            try:
                headers = {"Authorization": f"Bearer {create_token(user)}"}
                route = "regenerate" if mode.endswith("regenerate") else "event-sync"
                random.seed(31)
                response = client.post(
                    f"/api/games/{game_id}/{route}", headers=headers, json={"language": "zh"}
                )
                assert response.status_code == 200 and STORY[:12] in response.text
            finally:
                session_store.remove(game_id, user)
        records = [json.loads(line) for line in delivered.getvalue().splitlines()]
        (job,) = (r for r in records if r["event"] == "story_delivery")
        assert job["entry"] == ("regeneration" if mode.endswith("regenerate") else mode)
        assert job["outcome"] == ("ready" if mode == "prefetch" else "delivered")
        assert job["calls"] == job["usage_calls"] == len(calls) == 6
        assert job["known_tokens"] == 66 and job["duration_ms"] >= 200
        assert job["prose_calls"] == job["validation_calls"] == job["option_calls"] == 1
        assert job["first_retained"] and job["repairs"] == job["rewrites"] == 0
        rate = RATE | {"start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}
        summary = run(job, args=prices(tmp_path, rate))
        cost = summary["deliveries"][0]["usage"]["cost_per_success"]
        assert cost == (None if mode == "prefetch" else 0.00015)
        events = [r.__dict__["model_event"] for r in caplog.records if "model_event" in r.__dict__]
        assert sum(e.get("operation") == "json_parse" for e in events) == 1
        physical = [
            e for e in events if e["phase"] == "provider" and e["provider"] == "openai-compatible"
        ]
        assert len(physical) == 6
        assert 0 < timeouts[0] <= 2
        assert all(0 < t < timeouts[0] - 0.15 for t in timeouts[1:3])
        assert all(timeouts[0] < t < 20 - 0.15 for t in timeouts[3:])
        assert [e.get("budget_category") for e in physical] == [
            "auxiliary", "auxiliary", "auxiliary", "prose", "validation", "option"
        ]


def test_optional_person_cannot_multiply_transport_retries_or_take_story_calls(
    game: Any, delivered: io.StringIO
) -> None:
    with origin(503, 503, 503, STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        random.seed(31)
        saved = generate(loop, game_id, user)
        assert saved.status == "completed" and saved.result.event_description == STORY
        assert not snapshot(game_id, user).get("pending_character_introductions")
        assert not loop.player_state.pending_character_introductions
        job = row(delivered)
        assert job["calls"] == len(calls) == 6 and job["usage_calls"] == 3
        assert job["prose_calls"] == 1 and job["first_retained"]
        assert job["prompt_tokens"] is None and job["known_tokens"] == 33


@pytest.mark.parametrize("third_reply", ["{}", 503], ids=["content-repair", "stop-after-503"])
def test_english_optional_person_budget_does_not_leak_into_character_creation(
    game: Any, delivered: io.StringIO, third_reply: Any,
) -> None:
    from src.game.character_creation import CharacterCreator

    story = (
        "Mara turned the key and walked through the gate. Rain had washed the tracks away "
        "during the night. Beyond the gate, she saw an empty cart with one broken wheel. "
        "She set her pack down and bent to examine the trail of oats under the axle."
    )
    options = json.dumps({"options": [
        {"text": "Check the tracks", "effects": {"energy": -1}, "likely_choice": True},
        {"text": "Inspect the wheel", "effects": {"knowledge": 1}},
        {"text": "Ask the guard", "effects": {"mood": 1}},
    ]})
    with origin(
        "{}", 503, 503, story, JUDGE, options,
        503, 503, third_reply, *([] if third_reply == 503 else ['{"name":"Ellen","role":"Friend"}']), language="en"
    ) as (loop, game_id, user, calls):
        random.seed(31)
        saved = generate(loop, game_id, user)
        assert saved.status == "completed" and saved.result.event_description == story
        assert len(calls) == 6
        assert not snapshot(game_id, user).get("pending_character_introductions")
        # Standalone creation may repair content after two transient errors.
        # Exhausted transport cannot be reopened as a content retry.
        creator = CharacterCreator(loop.ai_generator, language="en")
        created = creator.generate_single_relationship_person(
            "Mara", "Inspect the border", {}, [], 0, 1
        )
        if third_reply == 503:
            assert created["name"] == "Person1" and len(calls) == 9
        else:
            assert created["name"] == "Ellen" and len(calls) == 10
        job = row(delivered)
        assert job["language"] == "en" and job["calls"] == 6 and job["prose_calls"] == 1


@pytest.mark.parametrize("quality", ["fast", "expert", "master"])
def test_slow_optional_person_cannot_expire_the_story(
    game: Any, delivered: io.StringIO, monkeypatch: pytest.MonkeyPatch, quality: str,
) -> None:
    from src.ai.budgets import _DEADLINES

    monkeypatch.setitem(_DEADLINES, quality, 3)
    timeouts: list[float] = []
    # Fast mode delivers without a separate consistency call.
    answers = ['{"name":"沈青","role":"参军"}', STORY]
    if quality != "fast":
        answers.append(JUDGE)
    answers.append(OPTIONS)
    with origin(
        *answers, delay_reply=(1, 0.8), timeouts=timeouts, quality=quality
    ) as (loop, game_id, user, calls):
        random.seed(31)
        saved = generate(loop, game_id, user)
        assert saved.status == "completed" and saved.result.event_description == STORY
        assert not snapshot(game_id, user).get("pending_character_introductions")
        job = row(delivered)
        assert job["calls"] == len(calls) == len(answers)
        assert job["usage_calls"] == len(answers) - 1
        assert job["first_retained"] and job["repairs"] == job["rewrites"] == 0
        assert 0 < timeouts[0] <= 0.3
        assert all(timeouts[0] < timeout < 2.75 for timeout in timeouts[1:])


@pytest.mark.parametrize("daily, stream", [(True, False), (False, True)])
@pytest.mark.parametrize(
    "missing", ["\ufeff", "\u200b\u200d", "\x01", "\ufe0f", "\u0301", "\u20dd", "\u115f\u1160\u3164\uffa0", None],
)
def test_edit_repairs_only_invisible_options(
    game: Any, delivered: io.StringIO, client: Any, daily: bool, stream: bool, missing: str | None,
) -> None:
    from tests.story_edit_case import sse

    updated = "于谦正沿石阶前往城楼。"
    labels = ["查看石阶🧑\u200d🚒", "Cafe\u0301 표지판", missing or "🏮"]
    offered = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": i == 0}
        for i, text in enumerate(labels)
    ]})
    replies = [updated] + ([JUDGE] if stream and not daily else []) + [offered]
    if missing:
        replies.append('{"options":[]}')
    with choice_game(*replies, daily=daily) as (session, game_id, headers, calls):
        source = session.game_loop.current_event
        request = dict(
            event_id=source.event_id, revision=source.revision, request_id="edit",
            full_story=source.event_description, segment_to_replace="山路", user_instruction="改为石阶",
        )
        url = f"/api/games/{game_id}/rewrite" + ("-stream" if stream else "")
        response = client.post(url, headers=headers, json=request)
        assert response.status_code == 200
        data = sse(response)[-1][1] if stream else response.json()
        event = data["event"]
        assert data["persisted"] and data["new_story"] == event["event_description"] == updated
        texts = [o["text"] for o in event["options"]]
        assert len(texts) == 3 and texts[:2] == labels[:2]
        if missing:
            assert any(c.isalnum() for c in texts[2])
        else:
            assert texts == labels
        if daily:
            assert sum(o["likely_choice"] for o in event["options"]) == 1
        session.game_loop.load_game(snapshot(game_id, session.user_id))
        assert session.game_loop.current_event.model_dump() == event
        assert len(calls) == len(replies)
    records = map(json.loads, delivered.getvalue().splitlines())
    (job,) = (r for r in records if r["event"] == "story_delivery")
    assert job["option_calls"] == 1 + int(bool(missing))
    assert job["option_fallback"] is bool(missing) and job["prose_calls"] == 1


def test_unseen_daily_menu_keeps_recommendation_through_two_local_repairs(game: Any) -> None:
    from src.ai.models import RecoverableGameEvent

    set_feature("protect_narrative_candidates", True)
    choices = json.loads(OPTIONS)["options"][:2]
    choices[0]["text"] = "按下保存游戏按钮"
    choices[1]["text"] = "带着舆图去城门核对道路"
    partial = json.dumps({"options": choices}, ensure_ascii=False)
    with origin(partial, partial) as (loop, game_id, user, calls):
        state = loop.player_state
        state.life_vision = "梳理刚发生的变化"
        state.current_event_data = RecoverableGameEvent(
            event_description=STORY, options=[], story_date="1421-04-11",
        ).model_dump()
        assert get_game_db().save_game_progress(game_id, state)
        prior = snapshot(game_id, user)
        loop.load_game(prior, resume_workers=False)
        session = GameLoopSession(loop, game_id, user)
        event = loop.generate_round_event(session=session)
        assert event.event_description == STORY and len(calls) == 2
        assert event.delivery_notice and event.options[0].text != choices[0]["text"]
        assert [o.text for o in event.options if o.likely_choice] == [choices[1]["text"]]
        loop.load_game(prior, resume_workers=False)
        replay = loop.generate_round_event(session=session)
        assert replay.options == event.options and len(calls) == 2


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("source", ["fresh", "cached", "shown", "malformed", "narrated"])
def test_recover_unseen_commands_only_for_an_empty_menu(
    game: Any, enabled: bool, source: str,
) -> None:
    from src.ai.models import GameEvent, RecoverableGameEvent
    from src.observability.story_delivery import delivery_scope

    set_feature("protect_narrative_candidates", enabled)
    choices = json.loads(OPTIONS)["options"]
    choices[1]["text"] = "拒绝点击存档按钮" if source == "narrated" else "按下保存游戏按钮"
    fresh = source not in ("cached", "shown")
    replies = [json.dumps({"options": choices})] if fresh else []
    with origin(*replies) as (loop, game_id, user, calls):
        partial = RecoverableGameEvent(event_description=STORY, options=[], story_date="1421-04-11")
        state = loop.player_state
        state.current_event_data = partial.model_dump()
        if source == "shown":
            state.current_event_data = GameEvent(event_description=STORY, options=choices).model_dump()
        elif source == "malformed":
            state.current_event_data["options"] = [{"text": "旧选项缺少效果"}]
        assert get_game_db().save_game_progress(game_id, state)
        prior = snapshot(game_id, user)
        loop.load_game(prior, resume_workers=False)
        session = GameLoopSession(loop, game_id, user)
        if source == "cached":
            session.set_cached_options(state.week, state.current_round, choices, STORY)
        with delivery_scope(loop) as delivery:
            event = loop.generate_round_event(session=session)
            delivery.finish("delivered")
        assert event and event.event_description == STORY and len(calls) == int(fresh)
        assert event.options[0].likely_choice and sum(o.likely_choice for o in event.options) == 1
        assert [o.text for o in event.options[::2]] == [o["text"] for o in choices[::2]]
        if source != "fresh" or not enabled:
            assert event.options[1].text == choices[1]["text"] and not event.delivery_notice
            return
        assert event.options[1].text == "先观察局势变化"
        assert event.delivery_notice and "本地" in event.delivery_notice.reason
        assert delivery.counts.option_fallback
        # A save failure may cause a second request for the same unfinished story.
        loop.load_game(prior, resume_workers=False)
        with delivery_scope(loop) as replay:
            restored = loop.generate_round_event(session=session)
            replay.finish("delivered")
        assert restored and restored.options == event.options and len(calls) == 1
        assert restored.delivery_notice == event.delivery_notice and replay.counts.option_fallback
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        assert snapshot(game_id, user)["current_event_data"] == restored.model_dump()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_missing_daily_choices_restore_the_published_event_only(
    game: Any, client: Any, stream: bool, restart: bool, fallback: bool,
) -> None:
    from src.ai.models import RecoverableGameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", fallback)
    choices = OPTIONS.replace("打开城门查看道路", "按下保存游戏按钮") if fallback else OPTIONS
    with origin(STORY, JUDGE, choices, day=7 if restart else 1) as (loop, game_id, user, calls):
        path = f"/api/games/{game_id}/event"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            random.seed(0)
            initial = client.post(path + "-sync", headers=headers)
            assert initial.status_code == 200 and len(calls) == 3
            published = snapshot(game_id, user)
            event = published["current_event_data"]
            assert initial.json() == event and event["event_description"] == STORY
            assert bool(event["delivery_notice"]) is fallback
            partial = dict(event, options=[])
            loop.player_state.current_event_data = partial
            loop.current_event = RecoverableGameEvent(**partial)
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            if restart:
                assert session_store.remove(game_id, user)
                loop.load_game(snapshot(game_id, user), resume_workers=False)
            session = session_store.put(game_id, loop, user_id=user, language="zh")
            # The old cache key does not prove the event, effects or recommendation.
            session.set_cached_options(
                loop.player_state.week, loop.player_state.current_round, list(reversed(event["options"])), STORY,
            )
            result = (
                client.get(path, headers=headers) if stream
                else client.post(path + "-sync", headers=headers)
            )
            assert len(calls) == 3 and result.status_code == 200
            assert event["event_id"] in result.text and event["options"][0]["text"] in result.text
            assert snapshot(game_id, user) == published
            assert loop.current_event.model_dump() == event
            assert client.post(path + "-sync", headers=headers).json() == event
            assert len(calls) == 3
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("difference", [
    "branch", "owner", "history", "revision", "body", "notice", "no_predecessor", "settled",
    "duplicate", "empty_effect", "blank_transition", "invisible", "control", "accent",
    "hidden_transition", "recorded_choice", "marked_duplicate",
])
def test_recovery_cannot_publish_an_unverified_set_of_daily_choices(
    game: Any, client: Any, difference: str,
) -> None:
    from src.ai.models import RecoverableGameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store
    from src.database.models import GameState

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        random.seed(0)
        assert generate(loop, game_id, user).status == "completed"
        state = loop.player_state
        if difference == "recorded_choice":
            state.decision_history.append({"event_id": loop.current_event.event_id, "choice": "离开城门"})
            assert get_game_db().save_game_progress(game_id, state)
        if difference == "settled":
            state.day_history.append({"day_index": 1, "choice": "离开城门"})
            assert get_game_db().save_game_progress(game_id, state)
        state.current_event_data = dict(state.current_event_data, options=[])
        loop.current_event = RecoverableGameEvent(**state.current_event_data)
        assert get_game_db().save_game_progress(game_id, state)
        saved = snapshot(game_id, user)
        with SessionLocal() as db:
            rows = (
                db.query(GameState).filter_by(game_id=game_id)
                .order_by(GameState.state_id.desc()).limit(2).all()
            )
            head = rows[0].state_id
            # Simulate historical rows lacking proof of a matching published set.
            prior = dict(rows[1].state_json)
            previous = dict(prior["current_event_data"])
            if difference == "branch":
                prior["save_branch"] = "earlier"
            elif difference == "owner":
                prior["player_name"] = "另一位主角"
            elif difference == "history":
                prior["decision_history"] = [{"choice": "回到北城"}]
            elif difference == "revision":
                previous["revision"] += 1
            elif difference == "body":
                previous["event_description"] = STORY + "天色已晚。"
            elif difference == "notice":
                previous["delivery_notice"] = dict(summary="旧版", reason="曾经补位", attempts_used=1)
            elif difference == "no_predecessor":
                previous["options"] = []
            elif difference in {
                "duplicate", "marked_duplicate", "empty_effect", "blank_transition",
                "invisible", "control", "accent", "hidden_transition",
            }:
                options = list(previous["options"])
                if difference in {"duplicate", "marked_duplicate"}:
                    suffix = "\ufe0f" if difference == "marked_duplicate" else ""
                    options[-1] = dict(options[-1], text=options[1]["text"] + suffix)
                elif difference == "empty_effect":
                    options[-1] = dict(options[-1], effects={})
                elif difference in {"blank_transition", "hidden_transition"}:
                    text = " " if difference == "blank_transition" else "\u2060"
                    options[-1] = dict(options[-1], transition_text=text)
                else:
                    marks = {"invisible": "\u200b\u2060\ufe0f", "control": "\x01", "accent": "\u0301"}
                    options[-1] = dict(options[-1], text=marks[difference])
                previous["options"] = options
            rows[1].state_json = dict(prior, current_event_data=previous)
            db.commit()

        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            headers = {"Authorization": f"Bearer {create_token(user)}"}
            result = client.post(f"/api/games/{game_id}/event-sync", headers=headers)
            assert len(calls) == 3 and result.status_code == 503 and STORY not in result.text
            assert snapshot(game_id, user) == saved and not loop.current_event.options
            with SessionLocal() as db:
                assert (
                    db.query(GameState.state_id).filter_by(game_id=game_id)
                    .order_by(GameState.state_id.desc()).first()[0] == head
                )
        finally:
            session_store.remove(game_id, user)


def test_recovery_cannot_commit_after_the_only_published_save_point_is_deleted(game: Any) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from src.ai.models import RecoverableGameEvent
    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.services.generation_snapshot import GenerationSnapshot

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        random.seed(0)
        assert generate(loop, game_id, user).status == "completed"
        db = get_game_db()
        missing = loop.player_state.model_copy(deep=True)
        missing.current_event_data = dict(missing.current_event_data, options=[])
        assert db.save_game_progress(game_id, missing)
        choice_source = db.create_save_point(game_id, user, loop.player_state, save_name="daily")
        assert choice_source and db.save_game_progress(game_id, missing)
        loop.player_state.current_event_data = missing.current_event_data
        loop.current_event = RecoverableGameEvent(**missing.current_event_data)
        source = snapshot(game_id, user)
        session = GameLoopSession(loop, game_id, user)
        transaction = GenerationSnapshot.start(loop, game_id, session)
        deleted = []

        def drop_checkpoint(_session, _transaction):
            deleted.append(db.delete_save_point(choice_source, user))

        # The read transaction ends before the recovery's write lock is taken.
        event.listen(Session, "after_transaction_end", drop_checkpoint, once=True)
        try:
            with pytest.raises(EventGenerationConflict):
                transaction.restore_daily_choices()
        finally:
            event.remove(Session, "after_transaction_end", drop_checkpoint)
        assert deleted == [True] and len(calls) == 3
        assert not loop.current_event.options and snapshot(game_id, user) == source


@pytest.mark.parametrize("source", ["fresh", "cached", "shown", "off"])
@pytest.mark.parametrize("case", ["duplicate", "two_flags", "blank"])
def test_weekly_visible_choices_only_before_first_display(game: Any, source: str, case: str) -> None:
    from src.ai.models import GameEvent, RecoverableGameEvent

    set_feature("protect_narrative_candidates", source != "off")
    choices = json.loads(OPTIONS)["options"]
    if case == "duplicate":
        choices[1]["text"] = choices[0]["text"] + "\u200b"
    elif case == "blank":
        choices[1]["text"] = "\u2800"
    else:
        choices[1]["likely_choice"] = True
    replies = [] if source in ("shown", "cached") else [json.dumps({"options": choices})]
    with origin(*replies, day=None) as (loop, game_id, user, calls):
        state = loop.player_state
        state.current_event_data = RecoverableGameEvent(event_description=STORY, options=[]).model_dump()
        if source == "shown":
            state.current_event_data = GameEvent(event_description=STORY, options=choices).model_dump()
        assert get_game_db().save_game_progress(game_id, state)
        loop.load_game(snapshot(game_id, user), resume_workers=False)
        session = GameLoopSession(loop, game_id, user)
        if source == "cached":
            session.set_cached_options(state.week, state.current_round, choices, STORY)
        event = loop.generate_round_event(session=session)
        assert event and event.event_description == STORY and len(calls) == len(replies)
        assert [o.text for o in event.options[::2]] == [row["text"] for row in choices[::2]]
        corrected = source == "fresh" and case != "two_flags"
        assert (event.options[1].text != choices[1]["text"]) == corrected
        assert bool(event.delivery_notice) == corrected
        assert [o.likely_choice for o in event.options] == [
            True, case == "two_flags" and source != "fresh", False
        ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("scenario", [
    "published", "fresh", "long", "english", "undated", "fragment", "long_fragment",
    "missing_id", "already_chosen", "provider_failure", "damaged_prior",
    "missing_menu", "broken_menu", "tiny", "cut_quote", "prior_fragment",
    "single", "question", "quote", "open_quote", "prior_open_quote", "single_fresh",
])
def test_weekly_choices_repair_does_not_replace_the_saved_chapter(
    game: Any, client: Any, stream: bool, scenario: str,
) -> None:
    from src.ai.models import GameEvent, StoryDeliveryNotice
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    text = "于谦展开旧舆图，重新核对粮道。\n\n边地来的信使走到窗边，低声说出夜间的所见。于谦没有追问，转身将那封文书收入木盒。"
    language = "en" if scenario == "english" else "zh"
    if language == "en":
        text = "Mara opened the ledger. She counted the coins and put them away."
    elif scenario.startswith("long"):
        text = STORY
    if scenario.endswith("fragment"):
        text = text[:-1] + "，她看着"
    elif scenario == "tiny":
        text = "他。"
    elif scenario == "cut_quote":
        text += "他转头问：“"
    elif scenario in ("single", "single_fresh"):
        text = "林岚亲手把书店大门的两把钥匙交给了房东。"
    elif scenario == "question":
        text = "“你准备明天把钥匙交还给房东吗？”"
    elif scenario == "quote":
        text = "“她把书店的钥匙交给了房东。”"
    elif scenario.endswith("open_quote"):
        text = "林岚说：“明天，我把书店的钥匙交给房东。"
    options = json.loads(OPTIONS)["options"]
    if language == "en":
        for row, label in zip(options, ["Check the figures", "Open the door", "Ask for more time"]):
            row["text"] = label
    fresh = scenario in ("fresh", "long", "english", "undated", "single_fresh")
    published = scenario in ("published", "single", "question", "quote")
    replies: list[Any] = [json.dumps({"options": options})] if fresh else []
    if scenario == "provider_failure":
        replies = [400]
    with origin(*replies, day=None, language=language) as (loop, game_id, user, calls):
        event = GameEvent(
            revision=8, event_description=text, options=options,
            delivery_notice=StoryDeliveryNotice(summary="原提示", reason="保留原通知", attempts_used=2),
        ).model_dump()
        state = loop.player_state
        if published or scenario in ("damaged_prior", "prior_fragment", "prior_open_quote"):
            old = json.loads(json.dumps(event))
            if scenario == "damaged_prior":
                old["options"][0]["text"] = "\u200b"
            state.current_event_data = old
            assert get_game_db().save_game_progress(game_id, state)
        partial = dict(event, options=[])
        if scenario == "missing_id":
            partial.pop("event_id")
        if scenario == "missing_menu":
            partial.pop("options")
        if scenario == "broken_menu":
            partial["options"] = [{"text": "缺少前期资料"}]
        if scenario == "undated":
            partial.pop("story_date")
        if scenario == "already_chosen":
            state.decision_history.append({"event_id": event["event_id"], "choice": "核对粮道"})
        state.current_event_data = partial
        assert get_game_db().save_game_progress(game_id, state)
        before = snapshot(game_id, user)
        loop.load_game(before, resume_workers=False)
        session = session_store.put(game_id, loop, user_id=user, language=language)
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        try:
            if scenario != "provider_failure":
                session.set_cached_options(state.week, state.current_round, list(reversed(event["options"])), text)
            visible = client.get(path + "/state", headers=headers).json()["current_event"]
            assert visible["event_description"] == text and visible["options"] == []
            response = (
                client.get(path + "/event", headers=headers) if stream
                else client.post(path + "/event-sync", headers=headers)
            )
            after = snapshot(game_id, user)
            assert len(calls) == len(replies)
            if not fresh and not published:
                assert "error" in response.text if stream else response.status_code >= 400
                assert before == after
                return
            assert visible == dict(event, options=[])
            assert response.status_code == 200 and event["event_id"] in response.text
            expected = dict(event, revision=event["revision"] + int(fresh))
            assert after["current_event_data"] == expected
            assert client.post(path + "/event-sync", headers=headers).json() == expected
            assert len(calls) == len(replies)
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("change", ["event_id", "revision", "story_date"])
def test_weekly_choice_cache_follows_the_exact_saved_source(game: Any, change: str) -> None:
    from src.ai.models import RecoverableGameEvent

    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    first = json.loads(OPTIONS)["options"]
    with origin(OPTIONS, json.dumps({"options": list(reversed(first))}), day=None) as (
        loop, game_id, user, calls,
    ):
        partial = RecoverableGameEvent(event_description=STORY, revision=2)
        state = loop.player_state
        state.current_event_data = partial.model_dump()
        db = get_game_db()
        assert db.save_game_progress(game_id, state)
        before = snapshot(game_id, user)
        session = GameLoopSession(loop, game_id, user)
        loop.load_game(before, resume_workers=False)
        event = loop.generate_round_event(session=session)
        loop.load_game(before, resume_workers=False)
        assert event and loop.generate_round_event(session=session) == event and len(calls) == 1
        assert event.event_id == partial.event_id and event.revision == partial.revision + 1
        raw = partial.model_dump()
        raw[change] = {"event_id": "other", "revision": 3, "story_date": "1421-04-11"}[change]
        loop.player_state.current_event_data = raw
        assert db.save_game_progress(game_id, loop.player_state)
        loop.load_game(snapshot(game_id, user), resume_workers=False)
        updated = loop.generate_round_event(session=session)
        assert updated and len(calls) == 2
        assert updated.event_id == raw["event_id"] and updated.story_date == raw["story_date"]
        assert updated.revision == raw["revision"] + 1
        assert updated.options == list(reversed(event.options))


def test_weekly_choices_after_an_actual_rewind_keep_the_branch(game: Any, client: Any) -> None:
    from src.ai.models import RecoverableGameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store
    from src.database.save_point_repository import SavePointRepository

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    with origin(OPTIONS, day=None) as (loop, game_id, user, calls):
        db = get_game_db()
        partial = RecoverableGameEvent(event_description=STORY, revision=2)
        state = loop.player_state
        state.current_event_data = partial.model_dump()
        point = db.create_save_point(game_id, user, state)
        assert point is not None
        original, _ = SavePointRepository().select_save_point(point, user)
        assert original and db.save_game_progress(game_id, state, restore=original)
        assert state.save_branch
        loop.load_game(snapshot(game_id, user), resume_workers=False)
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            response = client.post(
                f"/api/games/{game_id}/event-sync", headers={"Authorization": f"Bearer {create_token(user)}"}
            )
            assert response.status_code == 200 and len(calls) == 1
            after = snapshot(game_id, user)
            assert after["save_branch"] == state.save_branch
            assert after["current_event_data"] == response.json()
            assert dict(response.json(), options=[]) == dict(partial.model_dump(), revision=partial.revision + 1)
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("scenario", [
    "exact", "repeated", "changed", "beyond_limit", "legacy", "legacy_short", "legacy_cache",
    "legacy_mirror", "legacy_missing",
])
@pytest.mark.parametrize("revision", [1, 8])
def test_weekly_choices_repair_does_not_rebind_an_old_click(
    game: Any, client: Any, stream: bool, scenario: str, revision: int,
) -> None:
    from src.ai.models import GameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    protected = not scenario.startswith("legacy")
    set_feature("protect_narrative_candidates", protected)
    set_feature("daily_timeline_v2", False)
    restored = scenario in ("exact", "repeated")
    replies = [] if restored or scenario == "legacy_cache" else [OPTIONS]
    if scenario in ("legacy_short", "legacy_missing"):
        replies = [STORY, JUDGE, OPTIONS]
    with origin(*replies, STORY, JUDGE, _WEEKLY_SUMMARY, _WEEKLY_SUMMARY, day=None) as (
        loop, game_id, user, calls,
    ):
        prior = json.loads(OPTIONS)["options"]
        prior[0]["text"] = "保持城门关闭"
        text = STORY if scenario != "legacy_short" else "于谦展开舆图，吩咐守军关闭城门。"
        chapter = GameEvent(event_description=text, revision=revision, options=prior).model_dump()
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}

        def reload() -> None:
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            session_store.remove(game_id, user)
            loop.load_game(snapshot(game_id, user), resume_workers=False)
            session = session_store.put(game_id, loop, user_id=user, language="zh")
            if scenario == "legacy_cache" and loop.current_event and not loop.current_event.options:
                session.set_cached_options(
                    loop.player_state.week, loop.player_state.current_round,
                    json.loads(OPTIONS)["options"], text,
                )

        try:
            loop.player_state.current_event_data = chapter
            reload()
            visible = client.post(path + "/event-sync", headers=headers).json()
            assert visible == chapter
            loop.player_state.current_event_data = dict(chapter, options=[])
            if scenario == "legacy_mirror":
                loop.player_state.current_event_data["event_description"] = ""
                loop.player_state.last_round_full_story = text
            elif scenario == "legacy_missing":
                del loop.player_state.current_event_data["event_description"]
            if scenario == "changed":
                loop.player_state.life_vision = "核查粮道和关防"
            reload()
            if scenario == "repeated":
                reload()
            elif scenario == "beyond_limit":
                for _ in range(3):
                    reload()
            if stream and not protected:
                received = client.get(path + "/event", headers=headers)
                assert received.status_code == 200 and "event: complete" in received.text
            else:
                received = client.post(path + "/event-sync", headers=headers)
                assert received.status_code == 200
            after = snapshot(game_id, user)
            current = after["current_event_data"]
            route = path + ("/choice" if stream else "/choice-sync")
            if restored:
                assert current == visible and not calls
            else:
                assert current["options"][0]["text"] != visible["options"][0]["text"]
                assert len(calls) == len(replies)
                for payload in (
                    {"option_index": 0, "event_id": visible["event_id"], "revision": visible["revision"]},
                    {"option_index": 0},
                ):
                    stale = client.post(route, headers=headers, json=payload)
                    assert "error" in stale.text if stream else stale.status_code == 409
                    assert len(calls) == len(replies) and snapshot(game_id, user) == after
                if protected:
                    assert current["event_id"] == visible["event_id"] and current["revision"] == revision + 1
                else:
                    assert current["revision"] > 1 and current["event_id"] != visible["event_id"]
                    assert current["event_id"] in received.text
                    bare = client.post(
                        path + ("/custom-choice" if stream else "/custom-choice-sync"),
                        headers=headers, json={"custom_text": "让守卫继续关闭城门。"},
                    )
                    assert "error" in bare.text if stream else bare.status_code == 409
                    assert snapshot(game_id, user) == after and len(calls) == len(replies)
                    session_store.remove(game_id, user)
                    loop.load_game(after, resume_workers=False)
                    session_store.put(game_id, loop, user_id=user, language="zh")
                    assert client.post(path + "/event-sync", headers=headers).json() == current
            action = {"option_index": 0, "event_id": current["event_id"], "revision": current["revision"]}
            response = client.post(route, headers=headers, json=action)
            assert response.status_code == 200 and len(calls) == len(replies) + 4
            committed = snapshot(game_id, user)
            assert committed["decision_history"][-1]["choice"] == current["options"][0]["text"]
            if not restored:
                unbound = client.post(route, headers=headers, json={"option_index": 0})
                assert "error" in unbound.text if stream else unbound.status_code == 409
                replay = client.post(route, headers=headers, json=action)
                assert "event: complete" in replay.text if stream else replay.json() == response.json()
                assert len(calls) == len(replies) + 4 and snapshot(game_id, user) == committed
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("slot", [0, 1, 2])
def test_projected_weekly_choices_restore_exactly_the_shown_publication(
    game: Any, client: Any, stream: bool, slot: int,
) -> None:
    from src.ai.models import GameEvent, StoryDeliveryNotice
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store
    from src.game.daily_timeline import is_daily_timeline

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    with origin(day=None) as (loop, game_id, user, calls):
        db = get_game_db()
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        event = GameEvent(
            event_description=(
                "于谦亲手把粮仓大门的两把钥匙交给了信使。" if slot == 0
                else "于谦取出信封，翻看信使附上的旧舆图。他记下粮道的位置，收好那封信。"
            ),
            revision=5, options=json.loads(OPTIONS)["options"],
            delivery_notice=StoryDeliveryNotice(summary="原提示", reason="原来源", attempts_used=2),
        ).model_dump()
        state = loop.player_state
        state.current_round = slot
        state.current_event_data = event
        assert db.save_game_progress(game_id, state)
        loop.load_game(snapshot(game_id, user), resume_workers=False)
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            assert client.get(path + "/state", headers=headers).json()["current_event"] == event
        finally:
            session_store.remove(game_id, user)
        loop.player_state.current_event_data = dict(event, options=[])
        assert db.save_game_progress(game_id, loop.player_state)
        physical = snapshot(game_id, user)
        assert not is_daily_timeline(physical)
        set_feature("daily_timeline_v2", True)
        loop.load_game(physical, resume_workers=False)
        session = session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            date = loop.player_state.timeline["current_date"]
            expected = dict(event, story_date=date)
            session.set_cached_options(state.week, slot, list(reversed(event["options"])), event["event_description"])
            response = (
                client.get(path + "/event", headers=headers) if stream
                else client.post(path + "/event-sync", headers=headers)
            )
            assert not calls and response.status_code == 200
            assert event["event_id"] in response.text and date in response.text
            saved = snapshot(game_id, user)
            assert is_daily_timeline(saved) and saved["current_event_data"] == expected
            assert saved["current_round"] == slot
            loop.load_game(saved, resume_workers=False)
            assert client.post(path + "/event-sync", headers=headers).json() == expected
            assert not calls
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("scenario", ["new", "selected", "stale"])
def test_projected_weekly_choices_ignore_absent_or_already_settled_events(
    game: Any, client: Any, stream: bool, scenario: str,
) -> None:
    from src.ai.models import RecoverableGameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    replies = [] if scenario == "stale" else [STORY, JUDGE, OPTIONS]
    with origin(*replies, day=None) as (loop, game_id, user, calls):
        state = loop.player_state
        previous = "于谦核对了粮道的位置，随手收起舆图。"
        if scenario != "new":
            settled = dict(week=0, round=0, choice="核对粮道")
            state.round_history = [dict(settled, event_description=previous, summary="核对", effects={"energy": 1})]
            state.decision_history = [dict(settled, event=previous)]
            if scenario == "stale":
                state.current_event_data = RecoverableGameEvent(event_description=previous).model_dump()
            else:
                state.current_round = 1
        assert get_game_db().save_game_progress(game_id, state)
        physical = snapshot(game_id, user)
        set_feature("daily_timeline_v2", True)
        loop.load_game(physical, resume_workers=False)
        session_store.put(game_id, loop, user_id=user, language="zh")
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        try:
            response = (
                client.get(path + "/event", headers=headers) if stream
                else client.post(path + "/event-sync", headers=headers)
            )
            saved = snapshot(game_id, user)
            assert len(calls) == len(replies)
            if scenario == "stale":
                assert saved == physical
                assert "error" in response.text if stream else response.status_code == 409
            else:
                assert response.status_code == 200
                assert saved["current_event_data"]["event_description"] == STORY
                assert saved["timeline"]["day_index"] == (1 if scenario == "selected" else 0)
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cursor", [None, 0])
def test_projected_weekly_choices_without_proof_join_the_same_generation(
    game: Any, client: Any, stream: bool, cursor: Any,
) -> None:
    from src.ai.models import RecoverableGameEvent
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import get_or_start_round_event_generation, shutdown_sse_thread_pool
    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.session_store import session_store
    from tests.story_snapshot_fixture import before_provider_reply

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    with origin(STORY, JUDGE, OPTIONS, day=None) as (loop, game_id, user, calls):
        loop.player_state.current_event_data = RecoverableGameEvent(
            event_description="于谦刚收到一封回信，信使在外面等候。", revision=8,
        ).model_dump()
        for _ in range(2):
            assert get_game_db().save_game_progress(game_id, loop.player_state)
        set_feature("daily_timeline_v2", True)
        loop.load_game(snapshot(game_id, user), resume_workers=False)
        session = session_store.put(game_id, loop, user_id=user, language="zh")
        joined: list[bool] = []

        def subscribe() -> None:
            active = session.event_generation.current()
            try:
                operation, started = get_or_start_round_event_generation(loop, game_id, session, cursor)
            except EventGenerationConflict:
                joined.append(False)
            else:
                joined.append(not started and operation is active)

        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        try:
            with before_provider_reply(loop, subscribe):
                response = (
                    client.get(path + "/event", headers=headers) if stream
                    else client.post(path + "/event-sync", headers=headers)
                )
            assert joined == [True]
            assert response.status_code == 200 and len(calls) == 3
            assert snapshot(game_id, user)["current_event_data"]["event_description"] == STORY
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("mode", ["daily", "weekly", "migration"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("actions", [("save",), ("save-point", "save")])
def test_empty_choice_copies_restore_only_the_original_menu(
    game: Any, client: Any, mode: str, stream: bool, actions: tuple[str, ...],
) -> None:
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", mode == "daily")
    with origin(STORY, JUDGE, OPTIONS, day=1 if mode == "daily" else None) as (loop, game_id, user, calls):
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        session_store.put(game_id, loop, user_id=user, language="zh")
        try:
            random.seed(0)
            original = client.post(path + "/event-sync", headers=headers).json()
            assert len(calls) == 3 and original == snapshot(game_id, user)["current_event_data"]
            # An old incomplete snapshot already exists before the player presses Save.
            loop.player_state.current_event_data = dict(original, options=[])
            assert get_game_db().save_game_progress(game_id, loop.player_state)
            loop.load_game(snapshot(game_id, user), resume_workers=False)
            for action in actions:
                assert client.post(path + "/" + action, headers=headers).status_code == 200
            session_store.remove(game_id, user)
            if mode == "migration":
                set_feature("daily_timeline_v2", True)
            loop.load_game(snapshot(game_id, user), resume_workers=False)
            session_store.put(game_id, loop, user_id=user, language="zh")
            response = (
                client.get(path + "/event", headers=headers) if stream
                else client.post(path + "/event-sync", headers=headers)
            )
            if mode == "migration":
                original = dict(original, story_date=loop.player_state.timeline["current_date"])
            assert len(calls) == 3 and response.status_code == 200
            assert original["event_id"] in response.text
            assert snapshot(game_id, user)["current_event_data"] == original
            assert client.post(path + "/event-sync", headers=headers).json() == original
            assert len(calls) == 3
        finally:
            session_store.remove(game_id, user)


@pytest.mark.parametrize("change", ["delete", "modify"])
def test_empty_choice_copies_recheck_each_intermediate_row_at_commit(game: Any, change: str) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from src.ai.models import RecoverableGameEvent
    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.services.generation_snapshot import GenerationSnapshot
    from src.database.models import GameState

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        random.seed(0)
        assert generate(loop, game_id, user).status == "completed"
        db = get_game_db()
        state = loop.player_state
        state.current_event_data = dict(state.current_event_data, options=[])
        loop.current_event = RecoverableGameEvent(**state.current_event_data)
        intermediate = db.create_save_point(game_id, user, state)
        assert intermediate and db.save_game_progress(game_id, state)
        source = snapshot(game_id, user)
        tx = GenerationSnapshot.start(loop, game_id, GameLoopSession(loop, game_id, user))
        observed = []

        def alter_copy(_session, _transaction):
            if change == "delete":
                observed.append(db.delete_save_point(intermediate, user))
            else:
                with SessionLocal() as writer:
                    row = writer.get(GameState, intermediate)
                    assert row is not None
                    row.state_json = dict(row.state_json, life_vision="另一个愿望")
                    writer.commit()
                    observed.append(True)

        event.listen(Session, "after_transaction_end", alter_copy, once=True)
        try:
            with pytest.raises(EventGenerationConflict):
                tx.restore_daily_choices()
        finally:
            event.remove(Session, "after_transaction_end", alter_copy)
        assert observed == [True] and not loop.current_event.options
        assert len(calls) == 3 and snapshot(game_id, user) == source


@pytest.mark.parametrize("barrier", ["limit", "vision", "partial", "branch", "typed", "damaged"])
def test_empty_choice_copies_stop_at_the_first_unproven_row(game: Any, barrier: str) -> None:
    from sqlalchemy import text

    from src.ai.models import RecoverableGameEvent
    from src.ai.story_exceptions import StoryGenerationFailure
    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.services.generation_snapshot import GenerationSnapshot
    from src.database.models import GameState

    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        random.seed(0)
        assert generate(loop, game_id, user).status == "completed"
        db = get_game_db()
        state = loop.player_state
        full = state.current_event_data
        state.current_event_data = dict(full, options=[])
        loop.current_event = RecoverableGameEvent(**state.current_event_data)
        middle = db.create_save_point(game_id, user, state)
        assert middle
        if barrier == "limit":
            assert db.save_game_progress(game_id, state)
        elif barrier == "branch":
            from src.database.save_point_repository import SavePointRepository

            source, _ = SavePointRepository().select_save_point(middle, user)
            assert source and db.save_game_progress(game_id, state, restore=source)
            assert state.save_branch
        for _ in range(2):
            assert db.save_game_progress(game_id, state)
        if barrier not in {"limit", "branch"}:
            with SessionLocal() as writer:
                row = writer.get(GameState, middle)
                assert row is not None
                if barrier == "damaged":
                    writer.execute(
                        text("UPDATE game_states SET state_json = :data WHERE state_id = :pk"),
                        {"data": "{", "pk": middle},
                    )
                elif barrier == "typed":
                    from sqlalchemy.orm.attributes import flag_modified

                    row.state_json = dict(row.state_json, age=float(state.age))
                    flag_modified(row, "state_json")
                elif barrier == "vision":
                    row.state_json = dict(row.state_json, life_vision="新愿望")
                else:
                    other = dict(full, options=full["options"][:1])
                    row.state_json = dict(row.state_json, current_event_data=other)
                writer.commit()
        before = snapshot(game_id, user)
        tx = GenerationSnapshot.start(loop, game_id, GameLoopSession(loop, game_id, user))
        # A real rewind also fences the daily source with a fresh branch.
        with pytest.raises(EventGenerationConflict if barrier == "branch" else StoryGenerationFailure):
            tx.restore_daily_choices()
        assert snapshot(game_id, user) == before
        assert not loop.current_event.options and len(calls) == 3


@contextmanager
def _confirmed_partial_day(client: Any, *, old_branch: bool = False) -> Iterator[Any]:
    from src.api.deps import create_token
    from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
    from src.api.session_store import session_store
    from src.database.models import GameState

    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    set_feature("daily_timeline_v2", True)
    set_feature("save_point_confirmation", True)
    with origin(STORY, JUDGE, OPTIONS) as (loop, game_id, user, calls):
        path = f"/api/games/{game_id}"
        headers = {"Authorization": f"Bearer {create_token(user)}"}
        session_store.put(game_id, loop, user_id=user, language="zh")
        active = None
        try:
            random.seed(0)
            shown = client.post(path + "/event-sync", headers=headers).json()
            assert len(calls) == 3 and shown == snapshot(game_id, user)["current_event_data"]
            if old_branch:
                loop.player_state.current_event_data = dict(shown, options=[])
            database = get_game_db()
            point = database.create_save_point(game_id, user, loop.player_state)
            view = client.get(f"/api/games/load-save-point/{point}", headers=headers)
            assert view.status_code == 200
            result = client.post(path + "/confirm-save-point", headers={**headers, "If-Match": view.headers["etag"]})
            assert result.status_code == 200 and result.json()["success"]
            active = session_store.get(game_id, user).game_loop
            if not old_branch:
                assert client.post(path + "/event-sync", headers=headers).json() == shown
                # Simulate an already incomplete historical save on this same branch.
                active.player_state.current_event_data = dict(shown, options=[])
                assert database.save_game_progress(game_id, active.player_state)
                active.load_game(snapshot(game_id, user), resume_workers=False)

            def latest() -> Any:
                with SessionLocal() as db:
                    return db.query(GameState.state_id, GameState.state_json, GameState.collection_images).filter_by(
                        game_id=game_id,
                    ).order_by(GameState.state_id.desc()).first()

            head = latest()
            assert head.state_json["_collection_rewind"] is True and head.state_json["save_branch"]
            assert head.state_json["current_event_data"] == dict(shown, options=[])
            yield active, game_id, user, path, headers, shown, calls, latest
        finally:
            session_store.remove(game_id, user)
            if active is not None:
                active.shutdown()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", ["same", "copies", "off", "old", "private", "marker", "changed", "media"])
def test_confirmed_daily_menu_requires_the_exact_publication(game: Any, client: Any, stream: bool, case: str) -> None:
    from src.database.models import GameState

    set_feature("protect_narrative_candidates", case != "off")
    with _confirmed_partial_day(client, old_branch=case == "old") as data:
        active, game_id, user, path, headers, shown, calls, latest = data
        if case == "copies":
            for action in ("save-point", "save"):
                assert client.post(path + "/" + action, headers=headers).status_code == 200
        if case in ("private", "marker", "changed", "media"):
            with SessionLocal() as db:
                head, prior = db.query(GameState).filter_by(game_id=game_id).order_by(GameState.state_id.desc()).limit(2)
                if case == "private":
                    for row in (head, prior):
                        row.state_json = dict(row.state_json, _unknown=True)
                elif case == "marker":
                    for row in (head, prior):
                        row.state_json = dict(row.state_json, _collection_rewind="yes")
                elif case == "changed":
                    prior.state_json = dict(prior.state_json, life_vision="另一个愿望")
                else:
                    prior.collection_images = {"version": 1, "images": [], "unknown": ["item"]}
                db.commit()
        before = latest()
        reply = (
            client.get(path + "/event", headers=headers) if stream
            else client.post(path + "/event-sync", headers=headers)
        )
        after = latest()
        assert len(calls) == 3
        if case in ("same", "copies"):
            assert reply.status_code == 200 and shown["event_id"] in reply.text
            assert after.state_id == before.state_id + 1
            assert after.state_json == dict(before.state_json, current_event_data=shown)
            assert after.collection_images == before.collection_images
            assert active.current_event.model_dump() == shown
        else:
            assert "STALE_EVENT_REVISION" in reply.text if stream else reply.status_code == 409
            assert after.state_id == before.state_id and after.state_json == before.state_json
            assert not active.current_event.options


@pytest.mark.parametrize("change", ["marker", "media"])
def test_confirmed_daily_menu_rechecks_its_private_source_before_commit(game: Any, client: Any, change: str) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from src.api.services.event_generation_operation import EventGenerationConflict
    from src.api.services.generation_snapshot import GenerationSnapshot
    from src.api.session_store import session_store
    from src.database.models import GameState

    set_feature("protect_narrative_candidates", True)
    with _confirmed_partial_day(client) as data:
        active, game_id, user, _, _, _, calls, latest = data
        before = latest()
        tx = GenerationSnapshot.start(active, game_id, session_store.get(game_id, user))

        def switch(_session, _transaction):
            with SessionLocal() as writer:
                head = writer.get(GameState, before.state_id)
                if change == "marker":
                    head.state_json = dict(head.state_json, _collection_rewind=False)
                else:
                    head.collection_images = {"version": 1, "images": [], "unknown": ["item"]}
                writer.commit()

        event.listen(Session, "after_transaction_end", switch, once=True)
        try:
            with pytest.raises(EventGenerationConflict):
                tx.restore_daily_choices()
        finally:
            event.remove(Session, "after_transaction_end", switch)
        after = latest()
        assert after.state_id == before.state_id and not active.current_event.options and len(calls) == 3
        assert (after.state_json != before.state_json) if change == "marker" else (after.collection_images != before.collection_images)


@pytest.mark.parametrize("prior", ["pinned", "retired", "published"])
def test_confirmed_daily_menu_preserves_the_previous_portrait_grant(
    game: Any, client: Any, prior: str,
) -> None:
    from dataclasses import asdict

    from src.database.collection_snapshot import CollectionImageRef, branch_visibility, record_publication
    from src.database.models import GameState, Image, PortraitSelection
    from src.services.image.ownership import StoredImage
    from src.services.portrait_selection import selected_portrait_id

    set_feature("protect_narrative_candidates", True)
    with _confirmed_partial_day(client) as data:
        active, game_id, user, path, headers, shown, calls, latest = data
        branch = active.player_state.save_branch
        name = active.player_state.player_name
        with SessionLocal.begin() as db:
            # Both snapshots describe the original choice. A new selection can
            # become active independently, without changing either story row.
            old, new = [
                Image(
                    game_id=game_id, image_type="character", entity_key="player_main", entity_name=name,
                    prompt_text="fixture", storage_type="local", storage_path=f"{game_id}/character/{key}.png",
                    is_primary=key == "first", is_active=True,
                ) for key in ("first", "second")
            ]
            db.add_all([old, new])
            db.flush()
            old_id, new_id = old.image_id, new.image_id
            ref = CollectionImageRef("player", name, old_id, StoredImage.capture(old).fingerprint())
            for row in db.query(GameState).filter_by(game_id=game_id).order_by(GameState.state_id.desc()).limit(2):
                row.collection_images = {"version": 1, "images": [asdict(ref)]}
            if prior == "retired":
                old.is_active = False
            elif prior == "published":
                record_publication(old, branch)
            record_publication(new, branch)
            db.add(PortraitSelection(game_id=game_id, image_id=new_id, is_user_selected=True))

        def permitted() -> set[int]:
            with SessionLocal() as db:
                assert selected_portrait_id(db, game_id) == new_id
                scope = branch_visibility(db, game_id, branch)
                assert scope and scope.restrict_display
                return {
                    image.image_id for image in db.query(Image).filter_by(game_id=game_id, is_active=True)
                    if scope.permits("player", image)
                }

        before, visible = latest(), permitted()
        assert visible == ({new_id} if prior == "retired" else {old_id, new_id})
        result = client.post(path + "/event-sync", headers=headers)
        assert len(calls) == 3 and permitted() == visible
        if prior == "pinned":
            assert result.status_code == 409 and latest().state_id == before.state_id
            assert not active.current_event.options
        else:
            assert result.status_code == 200 and result.json() == shown
            assert [image["image_id"] for image in latest().collection_images["images"]] == [new_id]


def _enable_loopback_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false")
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "false")
    monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "true")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.mark.parametrize(
    "language, first, extra, tail, expected",
    [
        ("zh", "“有人在吗？”", "“有人在吗？”", "他又问了一次。", True),
        ("zh", "“有人在吗？”", "", "他轻声问道。", False),
        ("en", "One, two, ", "One, two, ", "the four beats rang through the room.", True),
        ("en", "Mara took the old ", "old ", "letter.", False),
        ("zh", "她把书放在窗台", "把书放在窗台", "，推开窗。", None),
        ("en", "She held the lamp", "She held the lamp", " and turned around.", None),
    ],
)
def test_an_unrequested_replay_is_a_private_metric_not_a_decision(
    delivered: io.StringIO, monkeypatch: pytest.MonkeyPatch, language: str, first: str,
    extra: str, tail: str, expected: bool | None,
) -> None:
    from src.observability.story_delivery import delivery_scope
    from tests.test_narrative_envelopes import DAILY, loopback

    _enable_loopback_recovery(monkeypatch)
    chunks: list[str] = []
    with loopback((first, "length"), extra + tail, OPTIONS, quality="fast") as (gen, calls):
        with delivery_scope(gen, "daily", language=language) as delivery:
            event = gen.generate_round_event(
                player_state=DAILY, language=language, round_number=0, round_context="",
                character_settings={}, stream_callback=chunks.append,
            )
            delivery.finish("delivered")
    body = first + (extra if expected is not None else "") + tail
    assert event.event_description == "".join(chunks) == body
    observed = row(delivered)
    assert observed["calls"] == len(calls) == 3
    assert observed["continuations"] == 1 and not observed["rewrites"]
    assert observed.get("unanchored_replay") is expected
    decoded = json.dumps(observed, ensure_ascii=False)
    assert first not in decoded and tail not in decoded


def test_unanchored_replay_accumulates_in_one_delivery_only(
    delivered: io.StringIO, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.observability.story_delivery import delivery_scope
    from tests.test_narrative_envelopes import DAILY, loopback

    _enable_loopback_recovery(monkeypatch)
    first = "“有人在吗？”"
    again = first + "他又问道。“有谁听得见？”"
    tail = "回应的只有屋檐上的雨声。"
    parts: list[str | tuple[str, str]] = [(first, "length"), (again, "length"), tail, JUDGE, OPTIONS]
    with loopback(*parts, (first, "length"), tail, JUDGE, OPTIONS) as (gen, calls):
        for expected, count, repeated in [(first + again + tail, 2, True), (first + tail, 1, False)]:
            with delivery_scope(gen, "daily", language="zh") as delivery:
                event = gen.generate_round_event(
                    player_state=DAILY, language="zh", round_number=0,
                    round_context="", character_settings={},
                )
                delivery.finish("delivered")
            assert event.event_description == expected
            observed = row(delivered)
            assert observed["continuations"] == count
            assert observed["unanchored_replay"] is repeated
            delivered.seek(0)
            delivered.truncate()
        assert len(calls) == 9
