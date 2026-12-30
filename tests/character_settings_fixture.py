"""Owned settings edits against the real game repository and bearer authentication."""

from scripts.model_smoke import _create_owned_fixture
from src.api.deps import create_token
from src.database.models import Game, SessionLocal


def settings_draft(initial, *, wrong_owner=False):
    owner, game_id = _create_owned_fixture(language="zh")
    with SessionLocal.begin() as db:
        db.get(Game, game_id).initial_state = initial
    if wrong_owner:
        owner, _ = _create_owned_fixture(language="zh")
    return game_id, {"Authorization": f"Bearer {create_token(owner)}"}
