"""Real daily projection reservations and the SDK share one HTTP call per attempt."""

from datetime import datetime, timedelta
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.settings import settings
from src.database.models import (
    Base,
    DailyWorldProjection as Projection,
    DailyWorldProjectionAttempt as Attempt,
    Game,
    GameState,
)
from src.game.world_projection_schema import compute_projection_source_hash
from src.services.daily_world_projection import DailyWorldProjectionService, MAX_DAILY_MODEL_CALLS
from src.services.daily_world_projection_repository import (
    DailyWorldProjectionRepository,
    ProjectionIdentity,
)
from tests import test_provider_attempts
from tests.test_provider_attempts import Endpoint, Reply

endpoint = test_provider_attempts.endpoint
pytestmark = pytest.mark.integration
ACCEPTED = Reply(text=json.dumps({"story_patch": {}, "option_patches": {"0": {}, "1": {}}}))


@pytest.fixture
def projection_store(tmp_path, endpoint: Endpoint):
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.sqlite'}", pool_size=1, max_overflow=0)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    now = (datetime.utcnow() + timedelta(days=1)).replace(hour=1, minute=0, second=0)
    day = {
        "event_id": "order",
        "revision": 1,
        "story": "林岚在店里整理订单。",
        "options": ["找店员询问", "核对票据"],
    }
    with sessions.begin() as db:
        db.add(Game(game_id=1, initial_state={}, language="zh"))
        db.flush()
        db.add(
            GameState(
                game_id=1, week=1, age=25, state_json={"player_name": "林岚", "day_history": [day]}
            )
        )
        row = DailyWorldProjectionRepository(db).ensure_projection(
            ProjectionIdentity(game_id=1, event_id="order", revision=1, day_index=0),
            compute_projection_source_hash(day["story"], day["options"]),
        )
        row.next_attempt_at = now - timedelta(seconds=1)
    original = settings.OPENAI_BASE_URL
    previous_key = settings.OPENAI_API_KEY
    try:
        url = str(endpoint.client.require_openai_client().base_url)
        assert url.startswith("http://127.0.0.1:")
        settings.OPENAI_BASE_URL = url
        settings.OPENAI_API_KEY = "loopback-only"
        yield sessions, now
    finally:
        settings.OPENAI_API_KEY = previous_key
        settings.OPENAI_BASE_URL = original
        engine.dispose()


@pytest.mark.parametrize(
    "case,amounts",
    [
        ("ok", [4096]),
        ("parameter", [4096, 4000]),
        ("range", [4096, 4000]),
        ("repeated", [4096, 4000, 4000]),
        ("interrupted", [4096, 4000, 4000]),
        ("denied", [4096]),
        ("optout", [4096]),
        ("unrelated", [4096, 4096]),
        ("busy", [4096, 4096]),
        ("cut", [4096, 4096]),
        ("redirect", [4096, 4096]),
    ],
)
def test_retry_parameters_only_change_on_the_next_reserved_call(
    projection_store, endpoint: Endpoint, case, amounts
):
    sessions, now = projection_store
    rejected = Reply(400, "Invalid max_tokens value")
    busy = Reply(503, "Invalid max_tokens value")
    plan = {
        "ok": [],
        "parameter": [rejected],
        "range": [Reply(422, "max_tokens outside valid range")],
        "repeated": [rejected, rejected],
        "interrupted": [rejected, busy],
        "denied": [Reply(400, "Invalid max_tokens value", should_retry="false")],
        "optout": [Reply(429, should_retry="false")],
        "unrelated": [Reply(400, "Invalid input")],
        "busy": [busy],
        "cut": [Reply(text=ACCEPTED.text, finish="length")],
        "redirect": [Reply(307, location="/v1/other")],
    }[case]
    endpoint.replies.extend([*plan, ACCEPTED])
    for index, amount in enumerate(amounts, start=1):
        # A new worker must recover the parameter from committed state.
        worker = DailyWorldProjectionService(
            session_factory=sessions, now_fn=lambda: now, worker_id=f"worker-{index}"
        )
        assert worker.run_once(now) == 1
        assert worker.run_once(now) == 0
        events = [event for event in endpoint.events if event.get("phase") == "provider"]
        with sessions() as db:
            row = db.query(Projection).one()
            ledger = db.query(Attempt).order_by(Attempt.attempt_id).all()
            assert (
                row.attempt_count == len(ledger) == len(endpoint.requests) == len(events) == index
            )
            assert ledger[-1].finished_at is not None
            assert str(events[-1]["attempt_id"]) == str(ledger[-1].attempt_id)
            assert endpoint.requests[-1]["max_tokens"] == amount
            if case in ("denied", "optout"):
                assert (
                    row.status == "degraded_unknown" and row.error_code == "provider_retry_denied"
                )
            elif index < len(amounts):
                assert row.status == "failed_retryable" and row.next_attempt_at > now
                now = row.next_attempt_at
            else:
                assert row.status in ("ready", "ready_no_change", "applied")
        if case in ("denied", "optout"):
            assert worker.run_once(now + timedelta(days=1)) == 0


def test_token_reduction_waits_for_another_daily_slot(projection_store, endpoint: Endpoint):
    sessions, now = projection_store
    endpoint.replies.extend([Reply(400, "Invalid max_tokens value"), ACCEPTED])
    worker = DailyWorldProjectionService(session_factory=sessions, now_fn=lambda: now)
    assert worker.run_once(now) == 1
    with sessions.begin() as db:
        row = db.query(Projection).one()
        now = row.next_attempt_at
        other = DailyWorldProjectionRepository(db).ensure_projection(
            ProjectionIdentity(game_id=1, event_id="earlier", revision=1, day_index=1), "a" * 64
        )
        other.status = "superseded"
        for _ in range(MAX_DAILY_MODEL_CALLS - 1):
            # Other uses of today's allowance count regardless of outcome.
            db.add(
                Attempt(
                    projection_id=other.projection_id,
                    game_id=1,
                    started_at=now,
                    finished_at=now,
                    outcome="success",
                )
            )
    assert worker.run_once(now) == 1
    assert len(endpoint.requests) == 1
    with sessions() as db:
        row = db.query(Projection).filter_by(event_id="order").one()
        assert row.error_code == "daily_call_cap"
        now = row.next_attempt_at
    assert worker.run_once(now) == 1
    assert [request["max_tokens"] for request in endpoint.requests] == [4096, 4000]


def test_direct_projection_stops_when_the_provider_refuses_retries(endpoint: Endpoint):
    from src.ai.summary_generator import SummaryGenerator
    from src.game.world_projection_schema import WorldProjectionExtractionError

    endpoint.replies.extend([Reply(429, should_retry="false"), ACCEPTED])
    with pytest.raises(WorldProjectionExtractionError) as error:
        SummaryGenerator(endpoint.client).extract_daily_world_projection(
            "林岚整理了订单。", ["核对订单", "找店员"]
        )
    assert error.value.code == "provider_retry_denied"
    assert len(endpoint.requests) == 1


def test_new_projection_revision_keeps_its_full_allowance(projection_store, endpoint: Endpoint):
    sessions, now = projection_store
    worker = DailyWorldProjectionService(session_factory=sessions, now_fn=lambda: now)
    endpoint.replies.extend([Reply(400, "Invalid max_tokens value"), ACCEPTED])
    assert worker.run_once(now) == 1
    with sessions.begin() as db:
        state = db.query(GameState).one()
        previous = state.state_json["day_history"][0]
        current = dict(previous, revision=2, story="林岚重新查阅了订单。")
        state.state_json = dict(state.state_json, day_history=[current])
        repo = DailyWorldProjectionRepository(db)
        repo.supersede(1, "order", before_revision=2)
        fresh = repo.ensure_projection(
            ProjectionIdentity(game_id=1, event_id="order", revision=2, day_index=0),
            compute_projection_source_hash(current["story"], current["options"]),
        )
        fresh.next_attempt_at = now
    assert worker.run_once(now) == 1
    assert [request["max_tokens"] for request in endpoint.requests] == [4096, 4096]
    with sessions() as db:
        assert db.query(Projection).filter_by(revision=1).one().status == "superseded"
        assert db.query(Projection).filter_by(revision=2).one().status in (
            "ready",
            "ready_no_change",
            "applied",
        )
