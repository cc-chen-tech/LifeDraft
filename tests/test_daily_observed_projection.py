"""Daily choices remain evidence. A request alone does not prove a response."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from config.feature_flags import reset_features, set_feature
from src.ai.models import GameEvent
from src.ai.summary_generator import SummaryGenerator
from src.database.models import DailyWorldProjection, DailyWorldProjectionAttempt, Game, GameState
from src.database.state_repository import StateRepository
from src.game.daily_timeline import build_daily_timeline
from src.game.round.daily_choice_processor import DailyChoiceProcessor
from src.game.state import PlayerState
from src.game.world_projection_resolver import resolve_world_context
from src.game.world_projection_schema import compute_projection_source_hash
from src.services.daily_world_projection import DailyWorldProjectionService
from tests import test_projection_retry_capacity as contract
from tests.test_daily_world_projection_rebuild import _latest_state, _seed_ready_projection
from tests.test_provider_attempts import Reply

pytestmark = pytest.mark.integration
endpoint = contract.endpoint
projection_store = contract.projection_store
FLAG = "daily_projection_observed_only"
REQUEST = "请求师父暂缓交铺"
SIGNAL = "韩生抵达西街，履行了与方如会面的约定。"
STORY = "师父在柜台前等答复。"
OBSERVED = {"location_updates": [{"action": "confirm", "character": "韩生", "location": "柜台"}]}
GUESSED = {
    "location_updates": [{"action": "move", "character": "韩生", "to": "西街"}],
    "commitment_updates": [{"action": "new", "description": "师父答应暂缓交铺", "parties": ["韩生"]}],
}


@pytest.fixture(autouse=True)
def enable_observations():
    set_feature("daily_world_projection_v1", True)
    set_feature("daily_enrichment_history", True)
    set_feature(FLAG, True)
    yield
    reset_features()


def _reply(story, options):
    return Reply(text=json.dumps({"story_patch": story, "option_patches": options}))


def _setup(store, language="zh", story=STORY, *, ready=False):
    sessions, now = store
    event = GameEvent(
        event_id="order", story_date="1934-09-23", event_description=story,
        options=[dict(text=REQUEST, effects={"relationships": {"韩生": -2}}),
                 dict(text=SIGNAL, effects={})],
    )
    state = PlayerState(
        timeline_version=2, timeline=build_daily_timeline(start_date=event.story_date, day_index=0),
        player_name="方如", relationships={"韩生": 53}, current_event_data=event.model_dump(),
        world_model_data={"character_locations": {"韩生": {"location": "柜台"}}},
    )
    with sessions.begin() as db:
        db.query(Game).one().language = language
        db.query(GameState).one().state_json = state.to_dict()
        row = db.query(DailyWorldProjection).one()
        row.source_hash = compute_projection_source_hash(story, event.options)
        row.story_date = event.story_date
        if ready:
            row.status = "ready"
            row.story_patch_json = OBSERVED
            row.option_patches_json = {"0": GUESSED, "1": {}}
    worker = DailyWorldProjectionService(session_factory=sessions, extraction_workers=1, now_fn=lambda: now)
    return worker, state, event


@pytest.mark.parametrize("language", ["zh", "en"])
def test_no_menu_over_http_and_no_false_empty_alarm(projection_store, endpoint, language):
    sessions, now = projection_store
    worker, _, event = _setup(projection_store, language)
    endpoint.replies.append(_reply({}, {}))
    assert worker.run_once(now) == 1
    messages = str(endpoint.requests[0]["messages"])
    assert STORY in messages and REQUEST not in messages and SIGNAL not in messages
    with sessions() as db:
        row = db.query(DailyWorldProjection).one()
        assert row.status == "ready_no_change"
        assert row.source_hash == compute_projection_source_hash(STORY, event.options)
        assert not row.coverage_json["requires_nonempty_patch"]
        assert not row.coverage_json["matched_spans"]
        assert row.coverage_json["observed_only"] and row.coverage_json["option_count"] == 2
        assert set(row.option_patches_json) == {"0", "1"}
        assert not any(any(patch.values()) for patch in row.option_patches_json.values())


@pytest.mark.parametrize("problem", ["invented", "empty"])
def test_retry_preserves_the_story_boundary(projection_store, endpoint, problem):
    sessions, now = projection_store
    worker, _, _ = _setup(projection_store, story=SIGNAL if problem == "empty" else STORY)
    endpoint.replies.extend([
        _reply({}, {"0": GUESSED} if problem == "invented" else {}),
        _reply(OBSERVED, {}),
    ])
    assert worker.run_once(now) == 1
    with sessions() as db:
        row = db.query(DailyWorldProjection).one()
        assert row.status == "failed_retryable"
        assert row.error_code == ("suspicious_empty" if problem == "empty" else "invalid_schema")
        retry_at = row.next_attempt_at
    restarted = DailyWorldProjectionService(session_factory=sessions, extraction_workers=1, now_fn=lambda: retry_at)
    assert restarted.run_once(retry_at) == 1
    assert len(endpoint.requests) == 2 and REQUEST not in str(endpoint.requests)
    with sessions() as db:
        row = db.query(DailyWorldProjection).one()
        assert row.status == "ready"
        assert row.story_patch_json["location_updates"] == OBSERVED["location_updates"]
        assert "西街" not in str(row.option_patches_json)
        assert db.query(DailyWorldProjectionAttempt).count() == 2


def _choose(worker, state, event):
    shown = [event]
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: state, current_event_getter=lambda: shown[0],
        current_event_setter=lambda v: shown.__setitem__(0, v),
        game_id_getter=lambda: 1, projection_lookup=worker.lookup_choice_projection,
    )
    args = dict(event_id=event.event_id, revision=event.revision, option_index=0)
    result = processor.make_choice(**args)
    assert processor.make_choice(**args) == result


@pytest.mark.parametrize("enabled", [False, True])
def test_first_application_of_old_ready_row_keeps_the_actual_choice(projection_store, enabled):
    sessions, _ = projection_store
    set_feature(FLAG, enabled)
    worker, state, event = _setup(projection_store, ready=True)
    _choose(worker, state, event)
    assert state.relationships["韩生"] == 51
    day = state.day_history[0]
    assert day["choice"] == REQUEST and day["choice_option_index"] == 0
    assert day["options"] == [o.model_dump() for o in event.options]
    assert REQUEST in str(state.continuity_ledger)
    assert state.world_projection_state["applied_sources"][0]["option_index"] == 0
    hard = resolve_world_context(state).hard_world_model
    assert hard.character_locations["韩生"].location == ("柜台" if enabled else "西街")
    assert bool(hard.active_commitments) != enabled
    with sessions() as db:
        assert db.query(DailyWorldProjection).one().option_patches_json["0"] == GUESSED


@pytest.mark.parametrize("mode", ["ordinary", "rebuild", "applied"])
def test_serial_application_preserves_approved_rebuild_and_replay(db_engine, tmp_path, mode):
    sessions = sessionmaker(bind=db_engine)
    with sessions() as db:
        game_id, history = _seed_ready_projection(db, with_audit=mode == "rebuild", backup_root=tmp_path)
        row = db.query(DailyWorldProjection).one()
        row.story_patch_json = OBSERVED
        row.option_patches_json = {"0": GUESSED, "1": {}}
        row.status = "applied" if mode == "applied" else "ready"
        db.commit()
    worker = DailyWorldProjectionService(session_factory=sessions, extraction_workers=1)
    worker.apply_ready_for_game(game_id)
    with sessions() as db:
        state = _latest_state(db, game_id)
    world = state["world_projection_state"]["world"]
    assert world["location_updates"][0]["location"] == ("柜台" if mode == "ordinary" else "西街")
    assert bool(world["commitment_updates"]) == (mode != "ordinary")
    if mode == "rebuild":
        assert state["day_history"] == history
    set_feature(FLAG, False)
    assert worker.apply_ready_for_game(game_id) == 0
    with sessions() as db:
        assert _latest_state(db, game_id) == state


@pytest.mark.parametrize("rewound", [False, True])
def test_only_an_actual_historical_rebuild_uses_the_original_contract(
    projection_store, endpoint, db_engine, tmp_path, rewound,
):
    _, now = projection_store
    sessions = sessionmaker(bind=db_engine)
    with sessions() as db:
        game_id, history = _seed_ready_projection(db, with_audit=True, backup_root=tmp_path)
        if rewound:
            menu = {
                key: history[0][key]
                for key in ("event_id", "revision", "story_date", "event_description", "options")
            }
            restored = PlayerState(
                timeline_version=2,
                timeline=build_daily_timeline(start_date=menu["story_date"], day_index=0),
                current_event_data=menu,
            )
            StateRepository._prepare_projection_rewind(db, game_id, restored)
            db.add(GameState(game_id=game_id, week=0, age=25, state_json=restored.to_dict()))
        else:
            row = db.query(DailyWorldProjection).one()
            row.status = "pending"
            row.next_attempt_at = now - timedelta(seconds=1)
            row.story_patch_json = row.option_patches_json = None
        db.commit()
    endpoint.replies.append(_reply(OBSERVED, {} if rewound else {"0": GUESSED, "1": {}}))
    worker = DailyWorldProjectionService(session_factory=sessions, now_fn=lambda: now, extraction_workers=1)
    assert worker.run_once(now) == 1
    assert ("与苏禾交谈" in str(endpoint.requests[0]["messages"])) != rewound
    if rewound:
        with sessions() as db:
            row = db.query(DailyWorldProjection).one()
            assert row.status == "ready" and row.coverage_json["observed_only"]
            assert not _latest_state(db, game_id)["day_history"]
        return
    worker.apply_ready_for_game(game_id)
    with sessions() as db:
        data = _latest_state(db, game_id)
        assert data["day_history"] == history
        assert "暂缓交铺" in str(data["world_projection_state"]["world"])


@pytest.mark.parametrize("enabled", [False, True])
def test_direct_extraction_preserves_indexes_and_the_disabled_contract(endpoint, enabled):
    set_feature(FLAG, enabled)
    endpoint.replies.append(_reply(OBSERVED, {} if enabled else {"1": GUESSED}))
    payload = SummaryGenerator(endpoint.client).extract_daily_world_projection(
        STORY, [REQUEST, SIGNAL], retry_count=1
    )
    assert (REQUEST in str(endpoint.requests)) != enabled
    assert set(payload.option_patches) == {0, 1}
    assert payload.option_patches[0].is_empty()
    assert payload.option_patches[1].is_empty() == enabled


def test_only_the_following_chapter_establishes_the_reply(projection_store, endpoint):
    sessions, now = projection_store
    worker, state, first = _setup(projection_store, ready=True)
    _choose(worker, state, first)
    before = deepcopy(state.day_history)
    assert not resolve_world_context(state).hard_world_model.active_commitments
    response = "韩生说：“好，交铺的事就缓两天。”"
    later = GameEvent(
        event_id="answer", story_date=state.timeline["current_date"],
        event_description=response, options=[dict(text=t, effects={}) for t in ("收好钥匙", "问工钱")],
    )
    state.current_event_data = later.model_dump()
    with sessions.begin() as db:
        db.query(GameState).one().state_json = state.to_dict()
    worker.ensure_world_projection(1, later, state)
    endpoint.replies.append(_reply({"commitment_updates": GUESSED["commitment_updates"]}, {}))
    assert worker.run_once(now) == 1
    assert response in str(endpoint.requests[0]["messages"]) and "问工钱" not in str(endpoint.requests)
    _choose(worker, state, later)
    assert state.day_history[:-1] == before
    assert state.world_projection_state["applied_through_day_index"] == 1
    terms = resolve_world_context(state).hard_world_model.active_commitments
    assert len(terms) == 1 and terms[0].description == "师父答应暂缓交铺"
    assert state.world_projection_state["world"]["commitment_updates"][0]["source"]["day_index"] == 1
