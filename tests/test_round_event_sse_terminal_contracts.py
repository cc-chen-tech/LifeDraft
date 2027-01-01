"""Provider-free wire contracts for durable round-event SSE subscribers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from tests.story_commit_fixture import isolated_story_settings  # noqa: F401

from src.ai.models import EventOption, GameEvent
from src.api.routers.gameplay import sse_helpers
from src.api.services.event_generation_operation import (
    EventGenerationConflict,
    EventGenerationCoordinator,
    EventGenerationKey,
    EventGenerationOperation,
)
from src.game.daily_timeline import build_daily_timeline

pytestmark = [pytest.mark.unit]


@dataclass
class _EventResult:
    description: str

    def model_dump(self) -> dict[str, Any]:
        return {"event_description": self.description, "options": [{"text": "继续"}]}


def _parse_frame(frame: str) -> tuple[str, int | None, object]:
    lines = frame.strip().splitlines()
    event_type = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
    event_id = next(
        (int(line.removeprefix("id: ")) for line in lines if line.startswith("id: ")),
        None,
    )
    payload = json.loads(
        next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
    )
    return event_type, event_id, payload


async def _frames(stream) -> list[tuple[str, int | None, object]]:
    return [_parse_frame(frame) async for frame in stream]


def _operation() -> EventGenerationOperation:
    return EventGenerationOperation(
        EventGenerationKey(game_id=880_001, week=3, round_number=2)
    )


@pytest.mark.asyncio
async def test_reconnect_replays_only_story_frames_after_cursor_then_completes(monkeypatch) -> None:
    operation = _operation()
    first_id = operation.publish_story("已收到的片段")
    second_id = operation.publish_story("断线后补发的片段")
    operation.complete(_EventResult("完整事件"))

    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, False),
    )

    events = await _frames(
        sse_helpers.stream_round_event(object(), 880_001, session=object(), last_event_id=first_id)
    )

    assert events == [
        ("status", None, {"phase": "resuming"}),
        ("status", None, {"phase": "completed"}),
        ("story", second_id, "断线后补发的片段"),
        ("complete", None, {"event_description": "完整事件", "options": [{"text": "继续"}]}),
    ]


@pytest.mark.asyncio
async def test_failed_worker_emits_error_without_complete(monkeypatch) -> None:
    operation = _operation()
    operation.publish_story("在失败前生成的片段")
    operation.fail("provider timed out")

    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, False),
    )

    events = await _frames(sse_helpers.stream_round_event(object(), 880_001, session=object()))

    assert events[-1] == ("error", None, {"error": "provider timed out"})
    assert all(event_type != "complete" for event_type, _, _ in events)
    assert all(event_type != "story" for event_type, _, _ in events)
    assert operation.snapshot_after(-1).chunks == ()


@pytest.mark.asyncio
async def test_started_daily_generation_announces_intent_and_resolved_mode(
    monkeypatch,
) -> None:
    async def _no_prefetch(*args, **kwargs):
        return None

    operation = EventGenerationOperation(
        EventGenerationKey(
            game_id=880_001,
            week=3,
            round_number=2,
            stage="daily",
            resolved_mode="generate_missing",
        )
    )
    monkeypatch.setattr(
        sse_helpers,
        "wait_for_demanded_daily_prefetch",
        _no_prefetch,
    )
    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, True),
    )

    stream = sse_helpers.stream_round_event(object(), 880_001, session=object())
    first = _parse_frame(await stream.__anext__())
    await stream.aclose()

    assert first == (
        "status",
        None,
        {
            "phase": "preparing",
            "operation_id": operation.operation_id,
            "requested_intent": "ensure_current",
            "resolved_mode": "generate_missing",
        },
    )


@pytest.mark.asyncio
async def test_failed_worker_emits_structured_retry_reason(monkeypatch) -> None:
    operation = _operation()
    operation.fail(
        "故事角色一致性检查连续未通过",
        failure={
            "code": "HIGH_CONFIDENCE_UNKNOWN_PERSON",
            "summary": "故事角色一致性检查连续未通过",
            "detail": "失败稿没有保存，也没有改动人物关系。",
            "retryable": True,
            "attempts_used": 3,
            "quality_level": "expert",
            "operation_id": operation.operation_id,
        },
    )
    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, False),
    )

    events = await _frames(sse_helpers.stream_round_event(object(), 880_001, session=object()))

    payload = events[-1][2]
    assert payload["error"] == "故事角色一致性检查连续未通过"
    assert payload["code"] == "HIGH_CONFIDENCE_UNKNOWN_PERSON"
    assert payload["retryable"] is True
    assert payload["operation_id"] == operation.operation_id


@pytest.mark.asyncio
async def test_generation_conflict_emits_one_terminal_error(monkeypatch) -> None:
    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            EventGenerationConflict("generation already running for another round")
        ),
    )

    events = await _frames(sse_helpers.stream_round_event(object(), 880_001, session=object()))

    assert events == [
        ("error", None, {"error": "generation already running for another round"})
    ]


@pytest.mark.asyncio
async def test_retry_status_includes_attempt_budget_metadata(monkeypatch) -> None:
    operation = _operation()
    operation.publish_phase(
        {
            "phase": "retry",
            "attempt": 2,
            "max_attempts": 3,
            "quality_level": "expert",
        }
    )
    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, False),
    )

    stream = sse_helpers.stream_round_event(object(), 880_001, session=object())
    first = _parse_frame(await stream.__anext__())
    second = _parse_frame(await stream.__anext__())
    await stream.aclose()

    assert first == ("status", None, {"phase": "resuming"})
    assert second == (
        "status",
        None,
        {
            "phase": "retry",
            "attempt": 2,
            "max_attempts": 3,
            "quality_level": "expert",
        },
    )


@pytest.mark.asyncio
async def test_reconnect_inside_repaired_candidate_keeps_received_prefix(monkeypatch) -> None:
    """重连游标已属于当前候选时，不得再次发 retry 清空已收到的前缀。"""
    operation = _operation()
    operation.publish_story("REJECTED")
    operation.publish_phase({"phase": "retry", "attempt": 2, "max_attempts": 3})
    fixed_a_id = operation.publish_story("FIXED-A")
    fixed_b_id = operation.publish_story("FIXED-B")
    operation.complete(_EventResult("FIXED-AFIXED-B"))
    monkeypatch.setattr(
        sse_helpers,
        "get_or_start_round_event_generation",
        lambda *args, **kwargs: (operation, False),
    )

    stream = sse_helpers.stream_round_event(
        object(), 880_001, session=object(), last_event_id=fixed_a_id
    )
    events = await _frames(stream)
    assert events[0] == ("status", None, {"phase": "resuming"})
    assert events[1] == ("status", None, {"phase": "completed"})
    assert events[2] == ("story", fixed_b_id, "FIXED-B")


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_story_settings")
async def test_daily_reconnect_inside_repaired_candidate_keeps_received_prefix() -> None:
    from src.api.session_store import session_store
    from src.game.daily_generation_intent import resolve_daily_generation_intent
    from tests.story_commit_fixture import saved_story

    with saved_story() as (game_id, user_id, loop, calls):
        session = session_store.get(game_id, user_id)
        resolution = resolve_daily_generation_intent("replace_current", loop.current_event)
        key = sse_helpers._build_daily_operation_key(game_id, loop, resolution)
        operation, _ = session.event_generation.get_or_create(key)
        operation.publish_story("REJECTED")
        operation.publish_phase({"phase": "retry", "attempt": 2, "max_attempts": 3})
        prose = loop.current_event.event_description
        fixed_a_id = operation.publish_story(prose[:5])
        fixed_b_id = operation.publish_story(prose[5:])
        operation.complete(loop.current_event)
        events = await _frames(sse_helpers.stream_regenerate(
            loop, game_id, session, last_event_id=fixed_a_id
        ))
        assert events == [
            ("status", None, {"phase": "resuming"}),
            ("status", None, {"phase": "completed"}),
            ("story", fixed_b_id, prose[5:]),
            ("complete", None, loop.current_event.model_dump()),
        ]
        assert not calls


def test_retry_discards_rejected_candidate_chunks_before_replay() -> None:
    operation = _operation()
    operation.publish_story("REJECTED")
    operation.publish_phase(
        {
            "phase": "retry",
            "attempt": 2,
            "max_attempts": 3,
            "quality_level": "expert",
        }
    )
    repaired_id = operation.publish_story("REPAIRED")

    snapshot = operation.snapshot_after(-1)

    assert snapshot.chunks == ((repaired_id, "REPAIRED"),)
    assert snapshot.retry_version == 1
    assert snapshot.retry_payload["phase"] == "retry"


def test_daily_regeneration_reconnect_does_not_start_a_second_transaction(
    monkeypatch,
) -> None:
    submitted = []

    class _Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    game_loop = SimpleNamespace(
        player_state=SimpleNamespace(
            timeline=build_daily_timeline(start_date="2026-08-08", day_index=7)
        ),
        current_event=SimpleNamespace(event_id="day-7-old", revision=4),
    )
    session = SimpleNamespace(event_generation=EventGenerationCoordinator())
    monkeypatch.setattr(sse_helpers, "_get_sse_thread_pool", lambda: _Pool())
    monkeypatch.setattr(
        sse_helpers,
        "_set_generation_resume_view",
        lambda *args, **kwargs: None,
    )

    first, should_start = sse_helpers._get_or_start_daily_regeneration(
        game_loop, 91, session, None
    )
    reconnected, reconnect_should_start = sse_helpers._get_or_start_daily_regeneration(
        game_loop, 91, session, 0
    )

    assert should_start is True
    assert reconnect_should_start is False
    assert reconnected is first
    assert len(submitted) == 1


def test_daily_replace_without_current_event_starts_missing_generation(
    monkeypatch,
) -> None:
    submitted = []

    class _Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    stale_event_data = GameEvent(
        event_id="stale-persisted-event",
        revision=9,
        story_date="2026-08-15",
        event_description="只存在于残留字段里的旧故事。",
        options=[
            EventOption(text="旧选项一", effects={}),
            EventOption(text="旧选项二", effects={}),
        ],
    ).model_dump()
    game_loop = SimpleNamespace(
        player_state=SimpleNamespace(
            timeline=build_daily_timeline(start_date="2026-08-08", day_index=7),
            current_event_data=stale_event_data,
        ),
        current_event=None,
    )
    session = SimpleNamespace(event_generation=EventGenerationCoordinator())
    monkeypatch.setattr(sse_helpers, "_get_sse_thread_pool", lambda: _Pool())
    monkeypatch.setattr(
        sse_helpers,
        "_set_generation_resume_view",
        lambda *args, **kwargs: None,
    )

    operation, should_start = sse_helpers._get_or_start_daily_operation(
        game_loop,
        156,
        session,
        "replace_current",
        None,
    )

    assert should_start is True
    assert operation.key.resolved_mode == "generate_missing"
    assert operation.key.base_event_id == ""
    assert len(submitted) == 1


def test_missing_daily_generation_forces_incomplete_event_out_of_resume_path(
    monkeypatch,
) -> None:
    event = GameEvent(
        event_id="day-7-new",
        revision=1,
        story_date="2026-08-15",
        event_description="补生成后的完整故事。",
        options=[
            EventOption(text="新选项一", effects={}),
            EventOption(text="新选项二", effects={}),
        ],
    )
    received_kwargs = {}

    class _GameLoop:
        player_state = SimpleNamespace()
        quality_level = "expert"

        def generate_round_event(self, **kwargs):
            received_kwargs.update(kwargs)
            return event

    operation = EventGenerationOperation(
        EventGenerationKey(
            game_id=156,
            week=1,
            round_number=7,
            stage="daily",
            resolved_mode="generate_missing",
        )
    )
    monkeypatch.setattr(
        sse_helpers,
        "_set_generation_resume_view",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        sse_helpers,
        "_trigger_round_illustration_generation",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.daily_recommended_prefetch.ensure_daily_recommended_prefetch",
        lambda *args, **kwargs: None,
    )

    sse_helpers._run_event_generation_operation(
        operation,
        _GameLoop(),
        156,
        SimpleNamespace(user_id=8),
    )

    assert received_kwargs["force_regenerate"] is True
    assert operation.snapshot_after(-1).result is event


def test_daily_replace_with_complete_event_starts_atomic_replacement(
    monkeypatch,
) -> None:
    submitted = []

    class _Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    event = GameEvent(
        event_id="day-7-old",
        revision=4,
        story_date="2026-08-15",
        event_description="完整的当天故事。",
        options=[
            EventOption(text="选项一", effects={}),
            EventOption(text="选项二", effects={}),
        ],
    )
    game_loop = SimpleNamespace(
        player_state=SimpleNamespace(
            timeline=build_daily_timeline(start_date="2026-08-08", day_index=7),
            current_event_data=event.model_dump(),
        ),
        current_event=event,
    )
    session = SimpleNamespace(event_generation=EventGenerationCoordinator())
    monkeypatch.setattr(sse_helpers, "_get_sse_thread_pool", lambda: _Pool())
    monkeypatch.setattr(
        sse_helpers,
        "_set_generation_resume_view",
        lambda *args, **kwargs: None,
    )

    operation, should_start = sse_helpers._get_or_start_daily_operation(
        game_loop,
        156,
        session,
        "replace_current",
        None,
    )

    assert should_start is True
    assert operation.key.resolved_mode == "replace_current"
    assert operation.key.base_event_id == "day-7-old"
    assert operation.key.base_revision == 4
    assert len(submitted) == 1


@pytest.mark.asyncio
async def test_slow_revision_heartbeat_never_restarts_a_new_or_resumed_subscriber() -> None:
    import asyncio

    operation = _operation()
    progress = {"phase": "retry", "attempt": 2, "max_attempts": 3}
    operation.publish_phase(progress)
    cursor = operation.publish_story("已收到的前缀")

    async def observe(last_id):
        stream = sse_helpers._stream_saved_operation(
            operation, None, operation.key.game_id, None, last_id,
            wait=sse_helpers.SubscriberWait(None, "sse"), source="replayed",
        )
        try:
            if last_id is None:
                assert _parse_frame(await stream.__anext__()) == ("status", None, progress)
            return _parse_frame(await stream.__anext__())
        finally:
            await stream.aclose()

    frames = await asyncio.wait_for(
        asyncio.gather(observe(None), observe(cursor)),
        timeout=sse_helpers.HEARTBEAT_INTERVAL + 12,
    )
    for kind, event_id, data in frames:
        assert kind == "status" and event_id is None
        assert data["heartbeat"] is True
        assert data["phase"] != "retry"
    snapshot = operation.snapshot_after(-1)
    assert snapshot.retry_payload == progress and snapshot.retry_version == 1
    assert snapshot.chunks == ((cursor, "已收到的前缀"),)
