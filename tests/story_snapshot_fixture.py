"""SQLite snapshots, authenticated requests and SDK response boundaries for story tests."""

from contextlib import contextmanager

import httpx
import pytest
from sqlalchemy import create_engine, select

from src.api.deps import create_token
from src.api.main import app
from src.database.models import Base, GameState, SessionLocal
from src.database.singletons import get_game_db
from tests.story_commit_fixture import REWRITE


@pytest.fixture
def db_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'parallel-writes.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(name="quality_reader")
def signed_quality_reader(story_edit_db, sample_user):
    """A signed-in reader and a real owner row for activation on load."""
    from src.api.session_store import session_store
    from src.database.models import Game

    owner = sample_user.user_id
    try:
        yield owner, {"Authorization": f"Bearer {create_token(owner)}"}
    finally:
        with SessionLocal() as db:
            games = list(db.scalars(select(Game.game_id).filter_by(user_id=owner)))
        for game in games:
            reader = session_store.get(game, owner)
            if reader and session_store.remove(game, owner):
                reader.game_loop.shutdown()


def snapshots(game_id):
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(GameState.state_json)
                .where(GameState.game_id == game_id)
                .order_by(GameState.state_id)
            )
        )


def client(user_id):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {create_token(user_id)}"},
    )


def append_conflicting_weekly_snapshot(game_id, state):
    """Reproduce pre-guard data without weakening the current writer or reader."""
    from src.database.collection_snapshot import new_game_state
    from src.database.state_repository import StaleGameState

    before = snapshots(game_id)
    with pytest.raises(StaleGameState, match="stale_event_revision"):
        get_game_db().save_game_progress(game_id, state)
    assert snapshots(game_id) == before
    with SessionLocal.begin() as db:
        db.add(new_game_state(
            db, game_id=game_id, week=state.week, age=state.age, state_json=state.to_dict(),
        ))
    assert snapshots(game_id)[-1]["current_event_data"] == state.current_event_data


def install_newer(game_id, loop, *, text=REWRITE):
    other = loop.player_state.model_copy(deep=True)
    other.current_event_data = {
        "event_id": "tower",
        "revision": 8,
        "event_description": text,
        "story_date": (other.timeline or {}).get("current_date", ""),
        "options": [{"text": "看图", "effects": {}}, {"text": "走下城楼", "effects": {}}],
    }
    other.resume_view = None
    other.established_facts.append({"fact": "另一会话已经核验道路。"})
    assert get_game_db().save_game_progress(game_id, other)
    return other.current_event_data


@contextmanager
def before_provider_reply(loop, callback):
    # Public HTTPX response hooks run after transport dispatch, before SDK parsing.
    http = loop.ai_generator.ai_client.client._client
    replies = []

    def on_response(response):
        replies.append(response.status_code)
        if len(replies) == 1:
            callback()

    http.event_hooks["response"].append(on_response)
    try:
        yield replies
    finally:
        http.event_hooks["response"].remove(on_response)
