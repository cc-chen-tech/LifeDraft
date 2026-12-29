"""HTTP contracts for durable, owned draft-origin replacement."""

import pytest

from src.api.deps import create_token
from src.database.models import Game, SessionLocal, User
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401

pytestmark = [pytest.mark.api, pytest.mark.usefixtures("isolated_story_settings")]


def _origin(revision=1, start_date="0960-01-01", age=20):
    return {
        "revision": revision,
        "start_date": start_date,
        "starting_age": age,
        "era_description": "北宋初年的州城",
        "life_stage_description": "初入成年的人生阶段",
        "world_context": "驿路与坊市连接地方社会",
    }


def _state():
    return {
        "player_name": "阿衡",
        "life_vision": "建立长久事业",
        "age": 20,
        "week": 0,
        "timeline_version": 2,
        "timeline": {"version": 2, "start_date": "0960-01-01", "day_index": 0},
        "day_history": [],
        "character_settings": {
            "story_origin": _origin(),
            "start_date": "0960-01-01",
            "era": {"year": 960},
            "age": {"age": 20, "birth_year": 940},
            "gender": {"gender": "female"},
            "world": {"description": "旧世界"},
        },
    }


@pytest.fixture
def owned_draft(client):
    with SessionLocal() as tx:
        user = User(private_id="ORIGIN-API", public_id="ORGAPI01")
        tx.add(user)
        tx.flush()
        game = Game(user_id=user.user_id, language="zh", initial_state=_state())
        tx.add(game)
        tx.commit()
        user_id, game_id = int(user.user_id), int(game.game_id)
    client.headers["Authorization"] = f"Bearer {create_token(user_id)}"
    return client, get_game_db(), game_id, user_id


def test_patch_story_origin_persists_before_returning_success(owned_draft):
    client, db, game_id, user_id = owned_draft
    candidate = {
        **_origin(revision=99, start_date="2026-08-13", age=28),
        "era_description": "2020年代中期的现代都市",
        "life_stage_description": "职业发展逐渐进入稳定探索期",
        "world_context": "AI工具与数字内容行业快速变化",
    }

    response = client.patch(
        f"/api/games/{game_id}/story-origin",
        json={"expected_revision": 1, "story_origin": candidate},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["story_origin"]["revision"] == 2
    assert body["timeline"]["current_date"] == "2026-08-13"
    persisted = db.load_saved_game(game_id, user_id)
    assert persisted["character_settings"]["story_origin"] == body["story_origin"]
    assert persisted["timeline"] == body["timeline"]


def test_patch_story_origin_returns_structured_revision_conflict(owned_draft):
    client, _, game_id, _ = owned_draft

    response = client.patch(
        f"/api/games/{game_id}/story-origin",
        json={"expected_revision": 8, "story_origin": _origin()},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "story_origin_revision_conflict"}


def test_patch_story_origin_returns_structured_lock(owned_draft):
    client, db, game_id, user_id = owned_draft
    played = db.load_saved_game(game_id, user_id)
    played["current_event_data"] = {"event_id": "day:0", "revision": 1}
    assert db.save_game_progress(game_id, PlayerState.from_dict(played))

    response = client.patch(
        f"/api/games/{game_id}/story-origin",
        json={"expected_revision": 1, "story_origin": _origin()},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "story_origin_locked"}
