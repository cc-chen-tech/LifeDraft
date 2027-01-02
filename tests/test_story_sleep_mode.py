"""Member narration uses the very same daily receipt as a manual choice."""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.feature_flags import set_feature
from src.api.deps import create_token
from src.api.routers import voice_reading
from src.api.routers.gameplay import choices
from src.api.routers.gameplay.sse_helpers import _settle_daily_choice
from src.api.session_store import session_store
from src.database.models import DailyWorldProjection, Game, SessionLocal, User
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from src.game.story_edit import story_source_digest
from src.game.world_projection_schema import compute_projection_source_hash
from tests import test_daily_chapter_prefetch as chapters
from tests.test_daily_chapter_prefetch import _saved

pytestmark = pytest.mark.integration
_switches = chapters._switches
game = chapters.game
GRANT = "STORY_SLEEP_MEMBER_PUBLIC_IDS"


@pytest.fixture
def reader_session(game, monkeypatch):
    monkeypatch.setenv(GRANT, "OTHER001, READER01")
    with SessionLocal.begin() as db:
        owner = User(public_id="READER01", private_id=uuid4().hex)
        db.add(owner)
        db.flush()
        uid = int(owner.user_id)
        db.get(Game, game.game_id).user_id = uid

    session = session_store.put(game.game_id, game, uid)
    try:
        yield session
    finally:
        session_store.remove(game.game_id, uid)


@pytest.fixture
def reader(reader_session):
    app = FastAPI()
    app.include_router(choices.router)
    app.include_router(voice_reading.router, prefix="/voice")
    headers = {"Authorization": f"Bearer {create_token(reader_session.user_id)}"}
    with TestClient(app, headers=headers) as client:
        yield client


def _submit(reader, game, route, *, index=1, sleep=True, digest=True):
    headers = {"X-Story-Source-Branch": "original"}
    if digest:
        headers["X-Story-Source-SHA256"] = story_source_digest(
            game.current_event, game.player_state.save_branch,
        )
    return reader.post(
        f"/{game.game_id}/{route}", headers=headers,
        json={"event_id": "day-0-event", "revision": 1, "option_index": index,
              **({"sleep_mode": True} if sleep else {})},
    )


def test_settings_are_account_scoped_and_sleep_is_never_a_saved_preference(reader, monkeypatch):
    assert reader.get("/voice/settings").json()["sleep_mode_available"] is True
    changed = reader.patch("/voice/settings", json={"auto_read_enabled": False})
    assert changed.json()["sleep_mode_available"] is True
    monkeypatch.delenv(GRANT)
    monkeypatch.setenv("STORY_VIDEO_MEMBER_PUBLIC_IDS", "READER01")
    monkeypatch.setenv("STORY_VOICE_DESIGN_MEMBER_PUBLIC_IDS", "READER01")
    settings = reader.get("/voice/settings").json()
    assert settings["sleep_mode_available"] is False
    assert settings["auto_read_enabled"] is False
    assert settings["enabled"] is True


def test_recheck_access_before_persisting_an_already_authorized_choice(
    reader, reader_session, game, monkeypatch,
):
    set_feature("daily_world_projection_v1", True)
    chapters._ready(*chapters._claim(game))
    assert reader.get("/voice/settings").json()["sleep_mode_available"] is True
    monkeypatch.delenv(GRANT)
    with pytest.raises(StaleGameState, match="sleep_mode_unavailable"):
        _settle_daily_choice(
            game, game.game_id, session=reader_session, event_id=game.current_event.event_id,
            revision=1, option_index=1, sleep_mode=True,
            source_digest=story_source_digest(game.current_event, game.player_state.save_branch),
        )
    assert _saved(game)["day_history"] == game.player_state.day_history == []
    assert game.current_event.event_id == "day-0-event"
    with SessionLocal() as db:
        assert db.query(DailyWorldProjection).count() == 0


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
def test_revocation_blocks_automatic_but_not_manual_choices(reader, game, route, monkeypatch):
    monkeypatch.setenv(GRANT, "OTHER001")
    denied = _submit(reader, game, route)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "SLEEP_MODE_UNAVAILABLE"
    assert _saved(game)["day_history"] == []
    assert _submit(reader, game, route, index=0, sleep=False).status_code == 200
    receipt, = _saved(game)["day_history"]
    assert receipt["choice_option_index"] == 0


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
@pytest.mark.parametrize("problem", ["wrong", "missing", "multiple", "unbound"])
def test_sleep_requires_the_exact_recommended_option_from_the_confirmed_source(reader, game, route, problem):
    if problem in {"missing", "multiple"}:
        game.current_event.options[1].likely_choice = problem != "missing"
        game.current_event.options[2].likely_choice = problem == "multiple"
        game.player_state.current_event_data = game.current_event.model_dump()
        assert get_game_db().save_game_progress(game.game_id, game.player_state)
    response = _submit(reader, game, route, index=0 if problem == "wrong" else 1, digest=problem != "unbound")
    assert response.status_code == 409 or ("event: error" in response.text and "event: complete" not in response.text)
    assert _saved(game)["day_history"] == []
    assert game.player_state.timeline["day_index"] == 0


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
@pytest.mark.parametrize("sleep", [True, False], ids=["sleep", "manual"])
def test_ready_recommendation_schedules_world_extraction_for_the_committed_next_day(reader, game, route, sleep):
    set_feature("daily_world_projection_v1", True)
    chapters._ready(*chapters._claim(game))
    with SessionLocal() as db:
        assert db.query(DailyWorldProjection).count() == 0

    response = _submit(reader, game, route, sleep=sleep)
    assert response.status_code == 200
    saved = _saved(game)
    assert saved["day_history"][0]["choice_result"]["prefetch_hit"]
    accepted = saved["current_event_data"]
    with SessionLocal() as db:
        job = db.query(DailyWorldProjection).one()
        assert job.game_id == game.game_id
        assert (job.day_index, job.story_date) == (1, accepted["story_date"])
        assert (job.event_id, job.revision) == (accepted["event_id"], accepted["revision"])
        assert job.source_hash == compute_projection_source_hash(accepted["event_description"], accepted["options"])


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
def test_sleep_commits_the_usual_daily_choice_once_even_if_delivery_repeats(reader, game, route):
    source = story_source_digest(game.current_event, game.player_state.save_branch)
    response = _submit(reader, game, route)
    assert response.status_code == 200
    if route == "choice":
        assert "event: complete" in response.text
    reader.post(
        f"/{game.game_id}/{route}",
        headers={"X-Story-Source-Branch": "original", "X-Story-Source-SHA256": source},
        json={"event_id": "day-0-event", "revision": 1, "option_index": 1, "sleep_mode": True},
    )
    saved = _saved(game)
    assert saved["timeline"]["day_index"] == 1
    receipt, = saved["day_history"]
    assert receipt["choice"] == "邀请邻居共建社区书店"
    assert receipt["recommendation_selected"] is True
    assert receipt["choice_source_digest"] == source


@pytest.mark.parametrize("enabled", [False, True])
def test_replay_never_retries_projection_but_a_cold_load_can_recover_it(reader, game, monkeypatch, enabled):
    set_feature("daily_world_projection_v1", enabled)
    chapters._ready(*chapters._claim(game))
    digest = story_source_digest(game.current_event, game.player_state.save_branch)
    attempts = []

    def unavailable(game_id, event, state, *, replacement):
        attempts.append(event.event_id)
        raise RuntimeError("projection queue unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("src.services.daily_world_projection.enqueue_accepted_daily_world_projection", unavailable)
        response = _submit(reader, game, "choice-sync")
        assert response.json()["prefetch_hit"] is True
        replay = reader.post(
            f"/{game.game_id}/choice-sync",
            headers={"X-Story-Source-Branch": "original", "X-Story-Source-SHA256": digest},
            json={"event_id": "day-0-event", "revision": 1, "option_index": 1, "sleep_mode": True},
        )
        assert replay.json() == response.json()
    assert attempts == (["day-1-event"] if enabled else [])
    saved = _saved(game)
    assert saved["current_event_data"]["event_id"] == "day-1-event"
    assert len(saved["day_history"]) == 1
    game._reconcile_daily_world_projections({"_game_id": game.game_id})
    with SessionLocal() as db:
        jobs = db.query(DailyWorldProjection).order_by(DailyWorldProjection.day_index)
        assert [job.event_id for job in jobs] == (["day-0-event", "day-1-event"] if enabled else [])
