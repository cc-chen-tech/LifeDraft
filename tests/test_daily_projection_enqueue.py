"""Accepted daily-event boundaries enqueue durable world projections."""

from dataclasses import replace

import pytest
from sqlalchemy import create_engine, event as sqlalchemy_event
from sqlalchemy.orm import Session
from sqlalchemy.orm import sessionmaker

from config.feature_flags import reset_features, set_feature
from src.ai.models import EventOption, GameEvent
from src.database.models import Base, DailyWorldProjection, Game, SessionLocal
from src.game.game_loop import GameLoop
from src.game.daily_timeline import build_daily_timeline
from src.game.state import PlayerState
from src.services.daily_world_projection import DailyWorldProjectionService
from tests.story_commit_fixture import GENERATION, saved_story
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401

pytestmark = [pytest.mark.unit]


def _event(revision: int = 1) -> GameEvent:
    return GameEvent(
        event_id="day-0-projection",
        revision=revision,
        story_date="2026-08-17",
        event_description="孙悟空在东海边看见一艘搁浅的小船。",
        options=[
            EventOption(text="上船查看", effects={}),
            EventOption(text="沿海岸寻找船主", effects={}),
        ],
    )


def _state(event: GameEvent) -> PlayerState:
    return PlayerState(
        timeline=build_daily_timeline(start_date="2026-08-17", day_index=0),
        timeline_version=2,
        current_event_data=event.model_dump(),
    )


def test_replacement_enqueue_supersedes_old_projection_in_one_commit(db_engine) -> None:
    """Removing the replacement transaction would leave an older row runnable."""
    sessions = sessionmaker(bind=db_engine)
    with sessions() as session:
        session.add(Game(game_id=156, initial_state={}))
        session.commit()

    service = DailyWorldProjectionService(session_factory=sessions)
    old = _event()
    state = _state(old)
    service.ensure_world_projection(156, old, state)

    replacement = _event(revision=2)
    service.ensure_replacement_world_projection(156, replacement, state)

    with sessions() as session:
        rows = (
            session.query(DailyWorldProjection)
            .order_by(DailyWorldProjection.revision)
            .all()
        )
        assert [(row.revision, row.status) for row in rows] == [
            (1, "superseded"),
            (2, "pending"),
        ]


def test_failed_ensure_commit_rolls_back_its_file_sqlite_row(tmp_path) -> None:
    """A nested savepoint must not commit a row before the outer transaction does."""

    engine = create_engine(f"sqlite:///{tmp_path / 'projection.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Game(game_id=160, initial_state={}))
        session.commit()

    class CommitFailsSession(Session):
        def begin(self, **kwargs):
            transaction = super().begin(**kwargs)

            class CommitFailure:
                def __enter__(self):
                    return transaction.__enter__()

                def __exit__(self, *_args) -> None:
                    raise RuntimeError("injected commit failure")

            return CommitFailure()

    failing_sessions = sessionmaker(bind=engine, class_=CommitFailsSession)
    event = _event()
    with pytest.raises(RuntimeError, match="injected commit failure"):
        DailyWorldProjectionService(
            session_factory=failing_sessions
        ).ensure_world_projection(160, event, _state(event))

    with sessions() as observer:
        assert observer.query(DailyWorldProjection).count() == 0


def test_failed_replacement_rolls_back_new_revision_and_supersede_in_file_sqlite(
    tmp_path,
) -> None:
    """A replacement failure must leave neither a new row nor a fenced old row."""
    from src.services.daily_world_projection_repository import (
        DailyWorldProjectionRepository,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'replacement.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Game(game_id=161, initial_state={}))
        session.commit()

    class SupersedeFailsRepository(DailyWorldProjectionRepository):
        def supersede(self, game_id: int, event_id: str, before_revision: int) -> int:
            super().supersede(game_id, event_id, before_revision)
            raise RuntimeError("injected supersede failure")

    old = _event()
    state = _state(old)
    service = DailyWorldProjectionService(session_factory=sessions)
    service.ensure_world_projection(161, old, state)
    with pytest.raises(RuntimeError, match="injected supersede failure"):
        DailyWorldProjectionService(
            session_factory=sessions,
            repository_factory=SupersedeFailsRepository,
        ).ensure_replacement_world_projection(161, _event(revision=2), state)

    with sessions() as observer:
        rows = observer.query(DailyWorldProjection).all()
        assert [(row.revision, row.status) for row in rows] == [(1, "pending")]


def test_late_replacement_revision_is_superseded_without_reopening_newer_work(
    tmp_path,
) -> None:
    """A delayed rev2 enqueue must not undo the accepted rev3 lifecycle."""
    engine = create_engine(f"sqlite:///{tmp_path / 'ordering.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Game(game_id=162, initial_state={}))
        session.commit()

    service = DailyWorldProjectionService(session_factory=sessions)
    state = _state(_event())
    service.ensure_world_projection(162, _event(), state)
    service.ensure_replacement_world_projection(162, _event(revision=3), state)
    service.ensure_replacement_world_projection(162, _event(revision=2), state)

    with sessions() as observer:
        rows = (
            observer.query(DailyWorldProjection)
            .order_by(DailyWorldProjection.revision)
            .all()
        )
        assert [(row.revision, row.status) for row in rows] == [
            (1, "superseded"),
            (2, "superseded"),
            (3, "pending"),
        ]


def test_replacement_serializes_callbacks_with_a_game_lock(tmp_path) -> None:
    """Without the per-game lock, concurrent revisions can both observe no newer row."""
    engine = create_engine(f"sqlite:///{tmp_path / 'locking.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Game(game_id=164, initial_state={}))
        session.commit()

    statements = []

    def capture_game_lock(_connection, _cursor, statement, _parameters, *_args):
        if "UPDATE games" in statement:
            statements.append(statement)

    sqlalchemy_event.listen(engine, "before_cursor_execute", capture_game_lock)
    try:
        service = DailyWorldProjectionService(session_factory=sessions)
        state = _state(_event())
        service.ensure_world_projection(164, _event(), state)
        service.ensure_replacement_world_projection(164, _event(revision=2), state)
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", capture_game_lock)

    assert statements


@pytest.mark.usefixtures("isolated_story_settings")
@pytest.mark.parametrize("refuse_save", [True, False])
def test_missing_day_enqueues_once_only_after_durable_save(db_engine, refuse_save) -> None:
    """Reject only the final snapshot, after the normal generation marker succeeded."""
    from src.api.routers.gameplay import sse_helpers
    from src.api.services.event_generation_operation import EventGenerationOperation
    from src.api.session_store import session_store

    with saved_story(*GENERATION, current=False) as (game_id, user_id, loop, calls):
        if refuse_save:
            with db_engine.begin() as db:
                db.exec_driver_sql(
                    "CREATE TRIGGER refuse_final BEFORE INSERT ON game_states "
                    "WHEN json_extract(NEW.state_json, '$.current_event_data.event_id') IS NOT NULL "
                    "BEGIN SELECT RAISE(ABORT, 'refused final save'); END"
                )
        operation = EventGenerationOperation(
            replace(
                sse_helpers.build_event_generation_key(game_id, loop),
                resolved_mode="generate_missing",
            )
        )
        sse_helpers._run_event_generation_operation(
            operation, loop, game_id, session_store.get(game_id, user_id)
        )
        result = operation.snapshot_after(-1)
        assert len(calls) == len(GENERATION)
        with SessionLocal() as db:
            jobs = db.query(DailyWorldProjection).filter_by(game_id=game_id)
            if refuse_save:
                assert result.status == "failed" and result.failure["code"] == "PERSISTENCE_FAILED"
                assert result.result is None and not result.chunks and jobs.count() == 0
                return
            assert result.status == "completed" and result.result == loop.current_event
            first = jobs.one().projection_id
        # A later reconciliation of this exact snapshot must reuse the job.
        DailyWorldProjectionService().ensure_world_projection(game_id, result.result, loop.player_state)
        with SessionLocal() as db:
            assert db.query(DailyWorldProjection).filter_by(game_id=game_id).one().projection_id == first


def test_daily_load_reconciles_current_and_explicit_pending_events_only(
    db_engine, monkeypatch
) -> None:
    """A broad history scan would silently enqueue legacy records on every load."""
    sessions = sessionmaker(bind=db_engine)
    with sessions() as session:
        session.add(Game(game_id=159, initial_state={}))
        session.commit()
    service = DailyWorldProjectionService(session_factory=sessions)
    current = _event()
    state = _state(current)
    state.day_history = [
        {
            "event_id": "day-7-explicit-pending",
            "revision": 1,
            "day_index": 7,
            "story_date": "2026-08-24",
            "event_description": "一封未署名的信被塞进书店门缝。",
            "options": [
                {"text": "拆开信", "effects": {}},
                {"text": "先收起来", "effects": {}},
            ],
            "world_projection_status": "pending",
        },
        {
            "event_id": "legacy-complete",
            "revision": 1,
            "day_index": 0,
            "story_date": "2026-08-17",
            "event_description": "旧日记录不应在 PR2 被全量回填。",
            "options": [
                {"text": "继续", "effects": {}},
                {"text": "停下", "effects": {}},
            ],
            "world_projection_status": "complete",
        },
        {
            "event_id": "malformed-pending",
            "revision": 1,
            "day_index": 8,
            "story_date": "2026-08-25",
            "event_description": "",
            "options": [
                {"text": "继续", "effects": {}},
                {"text": "停下", "effects": {}},
            ],
            "world_projection_status": "pending",
        },
    ]
    state_dict = state.to_dict()
    state_dict["_game_id"] = 159
    monkeypatch.setattr(
        "src.services.daily_world_projection.get_daily_world_projection_service",
        lambda: service,
    )

    set_feature("daily_world_projection_v1", True)
    try:
        loop = GameLoop(language="zh")
        loop.load_game(state_dict)
        loop.load_game(state_dict)
    finally:
        reset_features()

    with sessions() as session:
        rows = (
            session.query(DailyWorldProjection)
            .order_by(DailyWorldProjection.event_id)
            .all()
        )
        assert [(row.event_id, row.day_index, row.story_date) for row in rows] == [
            ("day-0-projection", 0, "2026-08-17"),
            ("day-7-explicit-pending", 7, "2026-08-24"),
        ]


def test_daily_load_reconciles_complete_evt_current_event(
    db_engine, monkeypatch
) -> None:
    """A valid persisted event ID must not be rejected by an ID-prefix heuristic."""
    sessions = sessionmaker(bind=db_engine)
    with sessions() as session:
        session.add(Game(game_id=165, initial_state={}))
        session.commit()
    service = DailyWorldProjectionService(session_factory=sessions)
    current = _event()
    current.event_id = "evt_5b4bc324"
    state_dict = _state(current).to_dict()
    state_dict["_game_id"] = 165
    monkeypatch.setattr(
        "src.services.daily_world_projection.get_daily_world_projection_service",
        lambda: service,
    )

    set_feature("daily_world_projection_v1", True)
    try:
        GameLoop(language="zh").load_game(state_dict)
    finally:
        reset_features()

    with sessions() as observer:
        assert [row.event_id for row in observer.query(DailyWorldProjection).all()] == [
            "evt_5b4bc324"
        ]


def test_daily_load_does_not_enqueue_current_event_with_generated_placeholder_id(
    db_engine, monkeypatch
) -> None:
    """A missing persisted ID must not become accepted through GameEvent defaults."""
    sessions = sessionmaker(bind=db_engine)
    with sessions() as session:
        session.add(Game(game_id=166, initial_state={}))
        session.commit()
    service = DailyWorldProjectionService(session_factory=sessions)
    current = _event()
    state = _state(current)
    state.current_event_data.pop("event_id")
    state_dict = state.to_dict()
    state_dict["_game_id"] = 166
    monkeypatch.setattr(
        "src.services.daily_world_projection.get_daily_world_projection_service",
        lambda: service,
    )

    set_feature("daily_world_projection_v1", True)
    try:
        GameLoop(language="zh").load_game(state_dict)
    finally:
        reset_features()

    with sessions() as observer:
        assert observer.query(DailyWorldProjection).count() == 0


@pytest.fixture
def daily_projection_provider(monkeypatch):
    """The default worker uses the real OpenAI SDK, pointed at this local endpoint."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from config.settings import settings

    requests = []
    response = {"failure": None}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(self.path)
            reason = response["failure"]
            status = 503 if reason == "503" else 200
            if status == 503:
                data = {"error": {"type": "server_error", "message": "Unavailable"}}
            else:
                payload = {
                    "story_patch": {},
                    "option_patches": {
                        "0": {"fact_updates": ["已登上小船。"]},
                        "1": {"fact_updates": ["沿岸寻找船主。"]},
                    },
                }
                data = {
                    "id": "local-projection",
                    "object": "chat.completion",
                    "created": 1,
                    "model": request["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": reason or "stop",
                            "message": {"role": "assistant", "content": json.dumps(payload)},
                        }
                    ],
                }
            content = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("E2E_DETERMINISTIC_STORY", "0")
        monkeypatch.setenv("ENABLE_MODEL_FALLBACK", "1")
        monkeypatch.setenv("ENABLE_TRUNCATION_RECOVERY", "1")
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "loopback-only")
        monkeypatch.setattr(
            settings, "OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1"
        )
        monkeypatch.setattr(settings, "OPENAI_MODEL", "deepseek-v4-flash")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield response, requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def daily_projection_game(temp_db_file, monkeypatch):
    from src.database.models import SessionLocal
    from src.database.state_repository import StateRepository

    engine, _ = temp_db_file
    monkeypatch.setitem(SessionLocal.kw, "bind", engine)
    with SessionLocal.begin() as session:
        game = Game(initial_state={}, language="zh")
        session.add(game)
        session.flush()
        game_id = int(game.game_id)
    return game_id, StateRepository()


@pytest.mark.parametrize(
    "failure, error", [("503", "provider_error"), ("length", "provider_truncated")]
)
@pytest.mark.parametrize("settled_first", [True, False])
def test_projection_reserves_each_transport_attempt_and_only_applies_a_complete_response(
    daily_projection_provider, daily_projection_game, failure, error, settled_first
):
    from datetime import datetime, timedelta

    from src.database.models import DailyWorldProjectionAttempt, GameState, SessionLocal
    from src.game.round.daily_choice_processor import DailyChoiceProcessor
    from src.services.daily_world_projection import RETRY_DELAYS

    response, requests = daily_projection_provider
    response["failure"] = failure
    game_id, repository = daily_projection_game
    event = _event()
    state = _state(event)
    assert repository.save_game_progress(game_id, state)
    now = (datetime.utcnow() + timedelta(days=1)).replace(hour=12)
    service = DailyWorldProjectionService(now_fn=lambda: now)
    service.ensure_world_projection(game_id, event, state)

    def settle():
        processor = DailyChoiceProcessor(
            player_state_getter=lambda: state,
            game_id_getter=lambda: game_id,
            current_event_getter=lambda: event,
            current_event_setter=lambda value: setattr(state, "current_event_data", value),
            language_getter=lambda: "zh",
            projection_lookup=service.lookup_choice_projection,
        )
        processor.make_choice(
            event_id=event.event_id,
            revision=event.revision,
            option_index=1,
            persist_callback=lambda candidate: repository.save_game_progress(game_id, candidate),
        )

    if settled_first:
        settle()
    assert service.run_once() == 1
    assert requests == ["/v1/chat/completions"]
    with SessionLocal() as session:
        row = session.query(DailyWorldProjection).one()
        attempt = session.query(DailyWorldProjectionAttempt).one()
        assert row.attempt_count == 1 and row.status == "failed_retryable"
        assert row.next_attempt_at == now + timedelta(seconds=RETRY_DELAYS[0])
        assert attempt.finished_at and attempt.outcome == "extraction_error"
        assert attempt.error_code == error
        saved = session.query(GameState).order_by(GameState.state_id.desc()).first().state_json
        assert saved["world_projection_state"]["applied_sources"] == []
        if settled_first:
            assert saved["day_history"][0]["world_projection_status"] == "pending"
        else:
            assert saved["current_event_data"]["event_id"] == event.event_id
    response["failure"] = None
    assert service.run_once() == 0
    assert len(requests) == 1
    now += timedelta(seconds=RETRY_DELAYS[0])
    assert service.run_once() == 1
    if not settled_first:
        settle()
        service.apply_ready_for_game(game_id)
    with SessionLocal() as session:
        row = session.query(DailyWorldProjection).one()
        assert row.attempt_count == len(requests) == 2
        attempts = session.query(DailyWorldProjectionAttempt).order_by(
            DailyWorldProjectionAttempt.attempt_id
        )
        assert [a.outcome for a in attempts] == ["extraction_error", "success"]
        assert row.status == "applied"
        saved = session.query(GameState).order_by(GameState.state_id.desc()).first().state_json
        assert saved["day_history"][0]["world_projection_status"] == "applied"
        layer = saved["world_projection_state"]
        assert [item["option_index"] for item in layer["applied_sources"]] == [1]
        assert [item["fact"] for item in layer["world"]["fact_updates"]] == ["沿岸寻找船主。"]


def test_projection_stops_at_failure_and_daily_limits_then_resumes_next_day(
    daily_projection_provider, daily_projection_game
):
    from datetime import datetime, timedelta, timezone

    from src.database.models import DailyWorldProjectionAttempt, SessionLocal
    from src.services.daily_world_projection import (
        MAX_DAILY_MODEL_CALLS,
        MAX_FAILED_EXTRACTION_ATTEMPTS,
        RETRY_DELAYS,
    )

    response, requests = daily_projection_provider
    response["failure"] = "503"
    game_id, repository = daily_projection_game
    now = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
        hour=4, minute=0, second=0, microsecond=0
    )
    midnight = now + timedelta(hours=12)  # Shanghai 00:00 is 16:00 UTC.
    service = DailyWorldProjectionService(now_fn=lambda: now, time_zone="Asia/Shanghai")

    # First revision exhausts its five attempts. A rewrite can use only the
    # remaining three game-wide slots until the next local calendar day.
    for revision in (1, 2):
        event = _event(revision)
        state = _state(event)
        assert repository.save_game_progress(game_id, state)
        service.ensure_replacement_world_projection(game_id, event, state)
        for delay in RETRY_DELAYS[:MAX_FAILED_EXTRACTION_ATTEMPTS]:
            assert service.run_once() == 1
            now += timedelta(seconds=delay)
            with SessionLocal() as session:
                row = session.query(DailyWorldProjection).filter_by(revision=revision).one()
                assert len(requests) == session.query(DailyWorldProjectionAttempt).count()
                if row.error_code == "daily_call_cap":
                    assert row.next_attempt_at == midnight.replace(tzinfo=None)
                    break
        if revision == 1:
            assert row.status == "degraded_unknown"
            assert len(requests) == MAX_FAILED_EXTRACTION_ATTEMPTS
            assert service.run_once() == 0
    assert row.error_code == "daily_call_cap"
    assert len(requests) == MAX_DAILY_MODEL_CALLS
    now = midnight - timedelta(microseconds=1)
    assert service.run_once() == 0
    response["failure"] = None
    now = midnight
    assert service.run_once() == 1
    with SessionLocal() as session:
        row = session.query(DailyWorldProjection).filter_by(revision=2).one()
        assert row.status == "ready"
        assert (
            len(requests)
            == session.query(DailyWorldProjectionAttempt).count()
            == MAX_DAILY_MODEL_CALLS + 1
        )


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize("body", ["", None, "她已到达北门。"])
def test_pending_projection_uses_current_story_but_keeps_the_committed_option(body):
    from scripts.model_smoke import _create_owned_fixture
    from src.database.singletons import get_game_db
    from src.game.round.daily_choice_processor import DailyChoiceProcessor
    from src.game.world_projection_resolver import resolve_world_context

    _, game = _create_owned_fixture(language="zh")
    database = get_game_db()
    event = _event()
    state = _state(event)
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: state,
        current_event_getter=lambda: GameEvent.model_validate(state.current_event_data),
        current_event_setter=lambda item: setattr(state, "current_event_data", item.model_dump() if item else None),
    )
    processor.make_choice(
        event_id=event.event_id, revision=event.revision, option_index=1,
        persist_callback=lambda staged: database.save_game_progress(game, staged),
    )
    saved = PlayerState.from_dict(database.load_game_state(game))
    row, = saved.day_history
    assert row["choice_option_index"] == 1 and row["choice"] == event.options[1].text
    row.update(event_description=body, story_text="旧稿。", full_story="旧节录。", choice=None)
    assert database.save_game_progress(game, saved)
    loaded = PlayerState.from_dict(database.load_game_state(game))
    assert loaded.day_history == [row]
    assert resolve_world_context(loaded).canonical_tail == ""
    set_feature("daily_world_projection_v1", True)
    try:
        tail = resolve_world_context(loaded).canonical_tail
        assert event.options[1].text in tail and event.options[0].text not in tail
        assert "旧稿" not in tail and "旧节录" not in tail
        assert ("她已到达北门。" in tail) == bool(body)
        assert loaded.day_history == [row]
    finally:
        reset_features()


def test_projection_lag_deduplicates_on_visible_fields_and_preserves_legacy_text():
    from src.game.world_projection_resolver import resolve_world_context

    state = _state(_event())
    first = {"day_index": 0, "event_description": "", "choice": "Wait", "story_text": "obsolete"}
    state.day_history = [
        first, {**first, "story_text": "superseded"}, {**first, "choice": "Leave"},
        {"day_index": 1, "story_text": "A letter arrived."},
        {"day_index": 2, "full_story": "It rained."},
    ]
    state.current_event_data = {"day_index": 3, "event_description": None, "full_story": "outdated"}
    set_feature("daily_world_projection_v1", True)
    try:
        tail = resolve_world_context(state).canonical_tail
        assert tail.count("Wait") == tail.count("Leave") == 1
        assert "A letter arrived." in tail and "It rained." in tail
        assert all(text not in tail for text in ("obsolete", "superseded", "outdated"))
    finally:
        reset_features()


@pytest.mark.parametrize("source", [
    {"event_description": "她推开门。"}, {"event_description": " 她推开门。 "},
    {"story_text": "她推开门。"}, {"full_story": "她推开门。"},
])
@pytest.mark.parametrize("unselected_first", [True, False])
def test_anonymous_mirrors_keep_each_committed_action_once(source, unselected_first):
    from src.game.world_projection_resolver import resolve_world_context

    state = _state(_event())
    state.current_event_data = None
    action = {"day_index": 0, "story_text": "她推开门。", "choice": "等待"}
    other = {"day_index": 0, **source, "choice_option_index": 1, "choice_text": "旧选择",
             "options": [{"text": "等待"}, {"text": "离开"}]}
    mirror = {**other, "choice_option_index": 0}
    pending = {"day_index": 0, "full_story": "她推开门。"}
    state.day_history = [action, other, mirror]
    state.day_history.insert(0 if unselected_first else 3, pending)
    set_feature("daily_world_projection_v1", True)
    try:
        tail = resolve_world_context(state).canonical_tail
        assert tail.count("等待") == tail.count("离开") == 1
        assert tail.index("等待") < tail.index("离开")
        assert tail.count("她推开门。") == 2
        assert "旧选择" not in tail
    finally:
        reset_features()


@pytest.mark.parametrize("status", ["retracted", "superseded", "pending", "failed"])
def test_anonymous_projection_skips_invalidated_actions_but_keeps_unprocessed_days(status):
    from src.game.world_projection_resolver import resolve_world_context

    state = _state(_event())
    first = {"day_index": 0, "event_description": "天已放晴。", "postprocessing_status": "pending"}
    state.day_history = [
        {**first, "status": "committed", "choice": "骑车"},
        {**first, "status": status, "choice": "乘船"},
        {**first, "day_index": 1, "choice": "步行"},
    ]
    state.current_event_data = {"day_index": 2, "event_description": "前方是一片桃林。"}
    set_feature("daily_world_projection_v1", True)
    try:
        tail = resolve_world_context(state).canonical_tail
        assert "乘船" not in tail
        assert "骑车" in tail and "步行" in tail and "桃林" in tail
    finally:
        reset_features()
