"""A settings change and a cold reload must preserve the same published menu."""

import pytest
from sqlalchemy import event
from sqlalchemy.orm.attributes import flag_modified

from config.feature_flags import set_feature
from src.ai.story_exceptions import StoryGenerationFailure
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import GenerationSnapshot
from src.api.session_store import session_store
from src.database.models import GameState, SessionLocal
from src.database.singletons import get_game_db
from tests.test_daily_chapter_length import chapter_api, start, tea_chapter  # noqa: F401

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.mark.parametrize("change", ["switch", "unchanged", "zero", "revision", "length", "menu"])
async def test_cold_manual_copy_matches_only_the_settled_publication(api, change):
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    state = loop.player_state
    db = get_game_db()
    url = f"{game_id}/settings"
    assert (await api.patch(url, json={"daily_chapter_length": "listen"})).is_success
    original = tea_chapter()
    original.published_chapter_length = "listen"
    if change == "menu":
        original.options[1].transition_text = ""
    state.timeline["game_over"] = False
    state.current_event_data = original.model_dump()
    assert db.save_game_progress(game_id, state)

    empty = dict(original.model_dump(), options=[])
    state.current_event_data = empty
    middle = state.model_copy(deep=True)
    if change == "zero":
        middle.timeline["game_over"] = 0
    elif change == "revision":
        middle.current_event_data["revision"] = float(original.revision)
    elif change == "length":
        del middle.current_event_data["published_chapter_length"]
    assert db.save_game_progress(game_id, middle)
    if change != "unchanged":
        assert (await api.patch(url, json={"daily_chapter_length": "standard"})).is_success
    # A later manual copy omits the settlement default, as a cold loader does.
    del state.timeline["game_over"]
    assert db.create_save_point(game_id, 1, state)
    before = db.load_saved_game(game_id, 1)
    loop.load_game(before, resume_workers=False)
    assert "game_over" not in loop.player_state.timeline
    transaction = GenerationSnapshot.start(loop, game_id, session)
    if change in ("switch", "unchanged"):
        assert transaction.restore_daily_choices() == original
        after = db.load_saved_game(game_id, 1)
        assert after["current_event_data"] == original.model_dump()
        assert after.get("daily_chapter_length", "standard") == (
            "listen" if change == "unchanged" else "standard"
        )
    else:
        with pytest.raises(StoryGenerationFailure):
            transaction.restore_daily_choices()
        assert db.load_saved_game(game_id, 1) == before
        assert not loop.current_event.options


@pytest.mark.parametrize("projection", ["first", "saved", "different_scene"])
async def test_weekly_projection_keeps_only_its_own_menu_after_switching_length(api, projection):
    set_feature("protect_narrative_candidates", True)
    set_feature("daily_timeline_v2", False)
    game_id = (await start(api))["game_id"]
    db = get_game_db()
    loop = session_store.get(game_id, 1).game_loop
    original = tea_chapter()
    original.story_date = ""
    original.options = original.options[:2]
    loop.player_state.current_event_data = original.model_dump()
    assert db.save_game_progress(game_id, loop.player_state)
    if projection != "first":
        set_feature("daily_timeline_v2", True)
        loop.load_game(db.load_saved_game(game_id, 1), resume_workers=False)
        original.story_date = loop.player_state.timeline["current_date"]
        if projection == "different_scene":
            loop.player_state.scene_versions["pending_weekly"] = "0:0:" + "a" * 64
        assert db.save_game_progress(game_id, loop.player_state)
    loop.player_state.current_event_data = dict(original.model_dump(), options=[])
    assert db.save_game_progress(game_id, loop.player_state)
    session_store.remove(game_id, 1)
    set_feature("daily_timeline_v2", True)
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    loop.load_game(db.load_saved_game(game_id, 1), resume_workers=False)
    session = session_store.put(game_id, loop, user_id=1)
    transaction = GenerationSnapshot.start(loop, game_id, session)
    expected = dict(original.model_dump(), story_date=loop.player_state.timeline["current_date"])
    if projection == "first":
        assert loop.player_state._loaded_weekly_slot == (0, 0)
        assert transaction.restore_weekly_choices().model_dump() == expected
    elif projection == "saved":
        assert transaction.restore_daily_choices().model_dump() == expected
    else:
        with pytest.raises(StoryGenerationFailure):
            transaction.restore_daily_choices()
        assert not db.load_saved_game(game_id, 1)["current_event_data"]["options"]
        return
    after = db.load_saved_game(game_id, 1)
    assert after["current_event_data"] == expected
    assert after["daily_chapter_length"] == "listen"


async def test_length_switch_cannot_hide_a_changed_revision_at_menu_commit(api):
    game_id = (await start(api))["game_id"]
    session = session_store.get(game_id, 1)
    loop = session.game_loop
    db = get_game_db()
    loop.player_state.current_event_data = tea_chapter().model_dump()
    assert db.save_game_progress(game_id, loop.player_state)
    loop.player_state.current_event_data["options"] = []
    point = db.create_save_point(game_id, 1, loop.player_state)
    assert point
    assert (await api.patch(f"{game_id}/settings", json={"daily_chapter_length": "listen"})).is_success
    loop.load_game(db.load_saved_game(game_id, 1), resume_workers=False)
    transaction = GenerationSnapshot.start(loop, game_id, session)

    def change_before_lock(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE games SET updated_at = updated_at"):
            with SessionLocal.begin() as writer:
                row = writer.get(GameState, point)
                row.state_json["current_event_data"]["revision"] = True
                flag_modified(row, "state_json")

    engine = SessionLocal.kw["bind"]
    event.listen(engine, "before_cursor_execute", change_before_lock)
    try:
        with pytest.raises(EventGenerationConflict):
            transaction.restore_daily_choices()
    finally:
        event.remove(engine, "before_cursor_execute", change_before_lock)
    latest = db.load_game_state(game_id)
    assert latest["current_event_data"]["revision"] is True
    assert not latest["current_event_data"]["options"] and not loop.current_event.options
