"""Length-sensitive recommendation identity and late handoff against real SQLite."""

import hashlib
import json
from contextlib import contextmanager

import pytest

from config.feature_flags import reset_features, set_feature
from src.api.routers.gameplay.sse_helpers import _settle_daily_choice
from src.api.routers.games import _set_chapter_length
from src.api.session_store import GameLoopSession
from src.database.models import DailyRecommendedPrefetch, Game, GameState, SessionLocal
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from src.game.game_loop import GameLoop
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.world_projection_schema import compute_projection_source_hash
from src.services import daily_recommended_prefetch as prefetch
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from tests.test_daily_recommended_prefetch import _event, _next_event, _state

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _switches():
    set_feature("daily_timeline_v2", True)
    set_feature("daily_listening_length", True)
    set_feature("daily_choice_payoff", False)
    set_feature("daily_recommended_prefetch", True)
    set_feature("daily_recommended_tts_prefetch", False)
    set_feature("daily_world_projection_v1", False)
    try:
        yield
    finally:
        reset_features()


@pytest.fixture
def game(db_engine):
    original = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=db_engine)
    loop = GameLoop(language="zh", quality_level="expert")
    try:
        with SessionLocal.begin() as db:
            row = Game(language="zh", initial_state={})
            db.add(row)
            db.flush()
            loop.game_id = row.game_id
        loop.player_state = _state()
        loop.current_event = _event()
        loop.current_event.options[1].likely_choice = True
        loop.player_state.current_event_data = loop.current_event.model_dump()
        loop._init_round_services()
        loop._daily_choice_processor.postprocess_callback = None
        assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
        yield loop
    finally:
        loop.shutdown()
        SessionLocal.configure(bind=original)
        db_engine.dispose()


def _change(loop, length, *, live=True):
    with SessionLocal.begin() as db:
        _set_chapter_length(db.get(Game, loop.game_id), loop.player_state, length)
    if live:
        loop.player_state.daily_chapter_length = length


def _enqueue(loop):
    pending = []
    task_id = prefetch.ensure_daily_recommended_prefetch(
        game_id=loop.game_id, user_id=None, game_loop=loop, submitter=pending.append,
    )
    assert task_id and len(pending) == 1
    return task_id


def _claim(loop):
    task_id = _enqueue(loop)
    with SessionLocal.begin() as db:
        token = DailyRecommendedPrefetchRepository(db).claim(task_id)
        assert token
        return task_id, token


def _ready(task_id, token, body="林默和邻居谈好房租。"):
    event = _next_event()
    event.event_description = body
    with SessionLocal.begin() as db:
        assert DailyRecommendedPrefetchRepository(db).mark_story_ready(
            task_id, token, event.model_dump(mode="json"),
        )


def _lookup(loop):
    return prefetch.resolve_choice_prefetch_for_game(
        game_id=loop.game_id, game_loop=loop, option_index=1,
    )


def _choose(loop, *, event_id=None, session=None, source_digest=None):
    return _settle_daily_choice(
        loop, loop.game_id, event_id=event_id or loop.current_event.event_id,
        revision=1, option_index=1, session=session, source_digest=source_digest,
    )


def _saved(loop):
    with SessionLocal() as db:
        return db.query(GameState.state_json).filter_by(game_id=loop.game_id).order_by(
            GameState.state_id.desc()
        ).first()[0]


@pytest.mark.parametrize("payoff", [False, True])
def test_only_listening_separates_both_halves_of_the_legacy_fingerprint(payoff):
    set_feature("daily_choice_payoff", payoff)
    state, event = _state(), _event()
    data = state.model_dump(mode="json", exclude={"scene_versions", "resume_view"})
    source = compute_projection_source_hash(event.event_description, event.options)
    payload = {"event": event.model_dump(mode="json"), "state": data}
    if payoff:
        payload["writer"] = "choice-payoff-v5"
        source = hashlib.sha256(("choice-payoff-v5:" + source).encode()).hexdigest()
    prior = source + hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert prefetch.canonical_prefetch_fingerprint(state, event) == prior
    state.daily_chapter_length = "listen"
    longer = prefetch.canonical_prefetch_fingerprint(state, event)
    assert longer[:64] != prior[:64] and longer[64:] != prior[64:]
    assert longer == prefetch.canonical_prefetch_fingerprint(dict(data, daily_chapter_length="listen"), event)
    assert prefetch.canonical_prefetch_fingerprint(state, event, language="en") == prior
    set_feature("daily_listening_length", False)
    assert prefetch.canonical_prefetch_fingerprint(state, event) == prior


@pytest.mark.parametrize("length", ["standard", "listen"])
def test_old_digest_only_row_is_compatible_only_with_the_original_mode(game, length):
    task_id, token = _claim(game)
    with SessionLocal.begin() as db:
        task = db.get(DailyRecommendedPrefetch, task_id)
        task.state_fingerprint = task.state_fingerprint[64:]
    _ready(task_id, token)
    _change(game, length)
    assert _choose(game)["prefetch_hit"] is (length == "standard")
    assert len(_saved(game)["day_history"]) == 1


@pytest.mark.parametrize("old,new", [("standard", "listen"), ("listen", "standard")])
def test_setting_change_replaces_a_claimed_task_and_fences_its_old_lease(game, old, new):
    _change(game, old)
    task_id, token = _claim(game)
    _change(game, new)
    replacement = _enqueue(game)
    assert replacement != task_id
    with SessionLocal.begin() as db:
        assert not DailyRecommendedPrefetchRepository(db).mark_story_ready(
            task_id, token, _next_event().model_dump(mode="json"),
        )
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"


@pytest.mark.parametrize("old,new", [("standard", "listen"), ("listen", "standard")])
@pytest.mark.parametrize("late", [False, True])
def test_detached_loop_cannot_publish_previous_length_or_lose_the_choice(game, old, new, late):
    _change(game, old)
    task_id, token = _claim(game)
    if late:
        assert not _choose(game)["prefetch_hit"]
    _ready(task_id, token)
    _change(game, new, live=False)
    if late:
        assert not prefetch._promote_demanded_prefetch(
            task_id=task_id, game_id=game.game_id, game_loop=game,
        )
    else:
        assert not _choose(game)["prefetch_hit"]
    saved = _saved(game)
    assert saved["timeline"]["day_index"] == 1 and not saved.get("current_event_data")
    assert len(saved["day_history"]) == 1 and saved["day_history"][0]["choice_option_index"] == 1
    assert game.current_event is None
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"


@pytest.mark.parametrize("length,chars,valid", [
    ("listen", 30, True), ("listen", 3200, True), ("listen", 3201, False), ("standard", 3000, False),
])
def test_cache_write_and_delivery_use_same_upper_limit_without_rejecting_short_stories(
    game, length, chars, valid,
):
    _change(game, length)
    task_id, token = _claim(game)
    event = _next_event()
    event.event_description = "书" * (chars - 1) + "。"
    projected = project_daily_choice(game.player_state, game.current_event, option_index=1).state
    _ready(task_id, token, event.event_description)
    hit = _lookup(game)
    if valid:
        prefetch._validate_prefetch_event_date(projected, event, language="zh", owner=game)
        assert hit.next_event == event
    else:
        assert hit.next_event is None and hit.invalid_reason == "story_too_long"
        with pytest.raises(RuntimeError, match="story_too_long"):
            prefetch._validate_prefetch_event_date(projected, event, language="zh", owner=game)


def test_queued_demanded_recovery_checks_current_settings_before_joining(game):
    task_id = _enqueue(game)
    assert not _choose(game)["prefetch_hit"]
    _change(game, "listen", live=False)
    pending = []
    probe = prefetch.probe_demanded_prefetch(
        game_id=game.game_id, game_loop=game, submitter=pending.append,
    )
    assert probe.status == "invalidated" and not probe.pending and not pending
    assert probe.task_id == task_id and not _saved(game).get("current_event_data")


def test_change_between_read_and_snapshot_guard_does_not_consume_old_ready_row(game):
    task_id, token = _claim(game)
    _ready(task_id, token)
    selected = _lookup(game)
    assert selected.next_event is not None
    _change(game, "listen", live=False)
    with SessionLocal.begin() as db:
        assert not prefetch.consume_ready_prefetch(db, selected)
        assert db.get(DailyRecommendedPrefetch, task_id).status == "story_ready"
    assert not _choose(game)["prefetch_hit"]
    assert len(_saved(game)["day_history"]) == 1


@contextmanager
def _change_before_game_lock(game, db_engine, length, *, before_retry=None):
    from sqlalchemy import event

    locks = []

    def change_before_lock(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE games SET updated_at = updated_at"):
            locks.append(True)
            if len(locks) == 1:
                _change(game, length, live=False)
            elif len(locks) == 2 and before_retry:
                before_retry()

    event.listen(db_engine, "before_cursor_execute", change_before_lock)
    try:
        yield locks
    finally:
        event.remove(db_engine, "before_cursor_execute", change_before_lock)


@pytest.mark.parametrize("old,new", [("standard", "listen"), ("listen", "standard")])
def test_change_before_locked_choice_save_settles_once_without_old_candidate(game, db_engine, old, new):
    _change(game, old)
    task_id, token = _claim(game)
    _ready(task_id, token)
    assert _lookup(game).next_event is not None
    event_id = game.current_event.event_id
    with _change_before_game_lock(game, db_engine, new) as locks:
        result = _choose(game)
    assert len(locks) == 2 and not result["prefetch_hit"]
    assert _choose(game, event_id=event_id) == result
    saved = _saved(game)
    assert saved.get("daily_chapter_length", "standard") == game.player_state.daily_chapter_length == new
    assert saved["timeline"]["day_index"] == 1 and len(saved["day_history"]) == 1
    assert (saved["energy"], saved["mood"]) == (47, 52)
    assert saved["day_history"][0]["choice_result"] == result
    assert saved["current_event_data"] is game.player_state.current_event_data is game.current_event is None
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=game.game_id).count() == 2
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"


@pytest.mark.parametrize("conflict", [
    "new_snapshot", "same_snapshot", "live_event", "branch", "retired", "write_failure",
])
def test_length_fallback_keeps_commit_guards_and_rolls_back(game, db_engine, conflict):
    session = GameLoopSession(game, game.game_id)
    task_id, token = _claim(game)
    _ready(task_id, token)

    def interrupt():
        if conflict in {"new_snapshot", "same_snapshot"}:
            newer = game.player_state.model_copy(deep=True)
            newer.current_event_data["event_description"] = "书店已经续租。"
            if conflict == "new_snapshot":
                assert get_game_db().save_game_progress(game.game_id, newer)
            else:
                with SessionLocal.begin() as db:
                    db.query(GameState).filter_by(game_id=game.game_id).one().state_json = newer.to_dict()
        elif conflict == "live_event":
            game.current_event.options[1].text = "签新合同"
        elif conflict == "branch":
            game.player_state.save_branch = "replaced"
        elif conflict == "retired":
            session.retired = True
        else:
            with SessionLocal.begin() as db:
                db.connection().exec_driver_sql("""
                    CREATE TRIGGER refuse_choice BEFORE INSERT ON game_states
                    BEGIN SELECT RAISE(ABORT, 'controlled SQLite refusal'); END;
                """)

    error = RuntimeError if conflict == "write_failure" else StaleGameState
    message = "daily_choice_persistence_failed" if conflict == "write_failure" else "stale_event_revision"
    with _change_before_game_lock(game, db_engine, "listen", before_retry=interrupt):
        with pytest.raises(error, match=message):
            _choose(game, session=session)
    saved = _saved(game)
    assert saved["day_history"] == game.player_state.day_history == []
    assert saved["current_event_data"]["event_id"] == game.current_event.event_id
    if conflict in {"new_snapshot", "same_snapshot"}:
        assert saved["current_event_data"]["event_description"] == "书店已经续租。"
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "story_ready"


def test_prefetch_disabled_keeps_a_single_save_and_leaves_the_task_alone(game, db_engine):
    task_id, token = _claim(game)
    _ready(task_id, token)
    set_feature("daily_recommended_prefetch", False)
    with _change_before_game_lock(game, db_engine, "listen") as locks:
        assert not _choose(game)["prefetch_hit"]
    assert len(locks) == 1 and len(_saved(game)["day_history"]) == 1
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "story_ready"


@pytest.mark.parametrize("payoff", [False, True])
def test_new_listening_task_can_promote_even_if_detached_loop_kept_old_setting(game, payoff):
    set_feature("daily_choice_payoff", payoff)
    _change(game, "listen", live=False)
    task_id, token = _claim(game)
    assert not _choose(game)["prefetch_hit"]
    _ready(task_id, token, "林默" * 1500)
    game.player_state.daily_chapter_length = "standard"
    probe = prefetch.probe_demanded_prefetch(game_id=game.game_id, game_loop=game)
    assert probe.event is not None and len(probe.event.event_description) == 3000
    assert game.player_state.daily_chapter_length == "listen"
    assert _saved(game)["current_event_data"]["event_id"] == probe.event.event_id
    assert len(_saved(game)["day_history"]) == 1


def test_setting_change_between_promotion_probe_and_locked_save_keeps_next_day_unpublished(game, db_engine):
    task_id, token = _claim(game)
    assert not _choose(game)["prefetch_hit"]
    _ready(task_id, token)
    with _change_before_game_lock(game, db_engine, "listen") as locks:
        promoted = prefetch._promote_demanded_prefetch(
            task_id=task_id, game_id=game.game_id, game_loop=game,
        )
    assert len(locks) == 1 and not promoted
    assert game.current_event is None and not _saved(game).get("current_event_data")
    assert len(_saved(game)["day_history"]) == 1
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "story_ready"


@pytest.mark.parametrize("demanded", [False, True])
@pytest.mark.parametrize("before_claim", [False, True])
@pytest.mark.parametrize("disable", [False, True])
def test_worker_fences_length_changes_at_claim_and_at_publication(game, demanded, before_claim, disable):
    from sqlalchemy import event
    from src.game.scheduled_events import ScheduledEvent
    from tests.story_round_transport import round_transport

    _change(game, "listen")
    game.player_state.scheduled_events = [
        ScheduledEvent(description="签订租约", scheduled_date="2026-08-14", parties=["林默"]).to_dict()
    ]
    assert get_game_db().save_game_progress(game.game_id, game.player_state)
    pending = []
    task_id = prefetch.ensure_daily_recommended_prefetch(
        game_id=game.game_id, user_id=None, game_loop=game, submitter=pending.append,
    )
    if demanded:
        assert not _choose(game)["prefetch_hit"]
        pending.clear()
        probe = prefetch.probe_demanded_prefetch(
            game_id=game.game_id, game_loop=game, submitter=pending.append,
        )
        assert probe.pending
    assert len(pending) == 1
    # The worker was already submitted. Do not schedule any new media or later days.
    set_feature("daily_recommended_prefetch", False)
    changed = []

    def switch_once(session):
        if changed:
            return
        changed.append(True)
        if disable:
            set_feature("daily_listening_length", False)
        else:
            _change(game, "standard", live=False)

    if before_claim:
        switch_once(None)
    event.listen(SessionLocal, "after_commit", switch_once)
    try:
        with round_transport(_next_event().model_dump_json()) as (_, args, _, requests, _):
            game.ai_generator.ai_client = args["option_generator"].client
            pending[0]()
    finally:
        event.remove(SessionLocal, "after_commit", switch_once)
    assert changed == [True] and len(requests) == (0 if before_claim else 1)
    with SessionLocal() as db:
        task = db.get(DailyRecommendedPrefetch, task_id)
        assert task.status == "invalidated" and task.error_code == "source_mismatch"
        assert task.next_event_json is None
    assert len(_saved(game)["day_history"]) == int(demanded)


def test_listening_cache_separates_conditional_actions_without_changing_the_other_modes():
    state, event = _state(), _event()
    state.daily_chapter_length = "listen"
    source = compute_projection_source_hash(event.event_description, event.options)
    data = state.model_dump(mode="json", exclude={"scene_versions", "resume_view"})
    for payoff in (False, True):
        set_feature("daily_choice_payoff", payoff)
        payload = {"event": event.model_dump(mode="json"), "state": data, "chapter_length": "daily-listen-v1"}
        origin = source
        if payoff:
            payload["writer"] = "choice-payoff-v5"
            origin = hashlib.sha256(("choice-payoff-v5:" + source).encode()).hexdigest()
        old_source = hashlib.sha256(("daily-listen-v1:" + origin).encode()).hexdigest()
        old_payload = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        value = prefetch.canonical_prefetch_fingerprint(state, event)
        assert (value[:64] != old_source) == payoff
        assert (value[64:] != old_payload) == payoff


@pytest.mark.parametrize("length", ["standard", "listen"])
@pytest.mark.parametrize("old_version", ["choice-payoff-v3", "choice-payoff-v4"])
def test_prefetch_with_an_older_cast_or_menu_cannot_be_reused(length, old_version):
    state, event = _state(), _event()
    state.daily_chapter_length = length
    set_feature("daily_choice_payoff", True)
    digest = compute_projection_source_hash(event.event_description, event.options)
    old = hashlib.sha256((old_version + ":" + digest).encode()).hexdigest()
    if length == "listen":
        old = hashlib.sha256(("daily-listen-v2:" + old).encode()).hexdigest()
    assert prefetch.canonical_prefetch_fingerprint(state, event)[:64] != old


@pytest.mark.parametrize("length", ["standard", "listen"])
def test_listening_guide_separates_prefetch_only_for_listening(length):
    state, event = _state(), _event()
    state.daily_chapter_length = length
    keys = ("daily_enrichment_history", "daily_story_evidence", "daily_world_projection_v1", "daily_choice_payoff")
    for key in keys:
        set_feature(key, True)
    set_feature("daily_listening_guide", False)
    baseline = prefetch.canonical_prefetch_fingerprint(state, event)
    set_feature("daily_listening_guide", True)
    experiment = prefetch.canonical_prefetch_fingerprint(state, event)
    assert (baseline[:64] != experiment[:64]) == (length == "listen")
    assert (baseline[64:] != experiment[64:]) == (length == "listen")
    for flag in keys[:-1]:
        set_feature(flag, False)
        assert prefetch.canonical_prefetch_fingerprint(state, event) == baseline
        set_feature(flag, True)
