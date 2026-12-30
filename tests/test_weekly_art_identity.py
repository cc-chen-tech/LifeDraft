"""Equal prose cannot establish an edit's identity after a weekly menu changes."""

import pytest

from src.database.models import Game, GameState
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from src.game.story_scene_version import scene_version_key
from src.services.image.scene_source import scene_source


@pytest.mark.integration
@pytest.mark.parametrize("history", ["unrelated", "verified_menu", "legacy", "prose_marker"])
def test_inherited_weekly_art_needs_evidence_before_and_after_conversion(
    story_edit_db, db_session, sample_user, monkeypatch, history,
):
    body = "于谦在城门口停下脚步。"
    old = dict(event_id="old", revision=1, event_description=body, options=[])
    options = [{"text": "入城", "effects": {}}, {"text": "等待", "effects": {}}]
    current = dict(old, event_id="new", revision=1, options=options)
    edit = scene_version_key(old, None)
    active = scene_version_key(current, None)
    prose = scene_version_key({"event_description": body}, None)
    versions = {"2:1": edit}
    if history == "legacy":
        versions = {}
    elif history == "prose_marker":
        versions = {"2:1": prose}
    raw = dict(week=2, current_round=1, age=25, current_event_data=current, scene_versions=versions)
    game = Game(user_id=sample_user.user_id, initial_state={})
    db_session.add(game)
    db_session.flush()
    if history == "verified_menu":
        generating = dict(raw, current_event_data=old, resume_view={"phase": "generating"})
        db_session.add(GameState(game_id=game.game_id, week=2, age=25, state_json=generating))
    db_session.add(GameState(game_id=game.game_id, week=2, age=25, state_json=raw))
    db_session.commit()

    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
    repo = get_game_db()
    weekly = repo.load_saved_game(game.game_id, sample_user.user_id)
    player = PlayerState.from_dict(weekly)
    first = player.to_dict()
    assert first["timeline"]["day_index"] == 16
    assert repo.save_game_progress(game.game_id, player)
    saved = repo.load_saved_game(game.game_id, sample_user.user_id)
    reloaded = PlayerState.from_dict(saved).to_dict()
    expected = {"unrelated": active, "verified_menu": edit}.get(history, prose)
    for snapshot in (weekly, first, saved, reloaded):
        source = scene_source(snapshot, 2, 1)
        assert {key for key in (prose, edit, active) if source.matches(key)} == {expected}
        assert source.matches(None) == (history == "legacy")
    for snapshot in (first, saved, reloaded):
        assert snapshot["scene_versions"].get("2:1") == (None if history == "legacy" else expected)
