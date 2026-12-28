"""Collection requests must address the story the reader actually saw."""

from uuid import uuid4

import pytest

from src.database.models import CollectionImageJob, GameState, SessionLocal
from src.game.state import PlayerState
from tests import collection_panel

panel = collection_panel.panel
pytestmark = pytest.mark.integration
BRANCH = "X-Story-Source-Branch"


def save(game, state):
    with SessionLocal.begin() as db:
        db.add(GameState(game_id=game, week=state.week, age=state.age, state_json=state.to_dict()))


@pytest.mark.parametrize("source", [None, "original", "f" * 32])
def test_rewound_collection_rejects_unbound_and_stale_requests_before_any_action(panel, source):
    client, base, state, game = panel
    state.save_branch = uuid4().hex
    save(game, state)
    headers = {} if source is None else {BRANCH: source}
    actions = [
        ("GET", "", None),
        ("GET", "/details", None),
        ("GET", "/image-jobs/old", None),
        ("POST", "/recognize-entities", {}),
        ("POST", "/add-entities", {"items": [], "characters": [], "landmarks": []}),
        ("POST", "/items/铜镜/regenerate-image", {"feedback": "保留花纹"}),
        ("POST", "/characters/小林/regenerate-image", {"feedback": "保留发色"}),
    ]
    for group, name in (("characters", "小林"), ("items", "铜镜"), ("landmarks", "旧桥")):
        actions.extend([
            ("POST", f"/{group}/create", {"name": "过期操作"}),
            ("POST", f"/{group}/{name}/generate-description", None),
            ("POST", f"/{group}/{name}/generate-image", None),
            ("DELETE", f"/{group}/{name}", None),
        ])
    for method, path, body in actions:
        response = client.request(method, base + path, headers=headers, json=body)
        assert response.status_code == 409, path
        assert response.json()["detail"]["code"] == "stale_collection_source"
    assert "铜镜" in state.items and "小林" in state.characters and "旧桥" in state.landmarks
    with SessionLocal() as db:
        assert not db.query(CollectionImageJob).filter_by(game_id=game).count()
    current = {BRANCH: state.save_branch}
    assert client.get(base + "/details", headers=current).status_code == 200
    assert client.delete(base + "/items/铜镜", headers=current).status_code == 200


def test_original_remains_compatible_but_not_if_a_different_worker_restored_the_save(panel):
    client, base, state, game = panel
    assert client.get(base).status_code == 200
    assert client.get(base, headers={BRANCH: "original"}).status_code == 200
    for raw in ([""], ["invalid"], ["original", "original"]):
        assert client.get(base, headers=[(BRANCH, v) for v in raw]).status_code == 400
    newer = PlayerState.from_dict(state.to_dict())
    newer.save_branch = uuid4().hex
    save(game, newer)
    assert client.delete(base + "/items/铜镜").status_code == 409
    assert "铜镜" in state.items
