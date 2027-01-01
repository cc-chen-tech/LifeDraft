"""Two different playable menus must not share a click revision in a weekly save."""

import json
from copy import deepcopy

import pytest

from config.feature_flags import set_feature
from src.ai.models import GameEvent
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from tests.story_snapshot_fixture import snapshots
from tests.test_story_delivery_metrics import game  # noqa: F401
from tests.test_story_delivery_metrics import OPTIONS, STORY, origin, snapshot

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("game")]


def _menu(size=3):
    options = json.loads(OPTIONS)["options"]
    if size == 4:
        options.append(dict(options[2], text="查看路上的车队"))
    return GameEvent(event_description=STORY, options=options[:size]).model_dump()


@pytest.mark.parametrize("store", ["progress", "snapshot", "manual"])
@pytest.mark.parametrize("change", [
    "two", "same", "advance", "drop_first", "drop_last", "four_to_three",
    "reorder", "effects", "replace", "rollback", "new_id", "rebound", "body", "unrelated_id",
])
def test_game_writer_keeps_published_weekly_menu_identity(store, change):
    set_feature("daily_timeline_v2", False)
    db = get_game_db()
    with origin(day=None) as (loop, gid, user, calls):
        state = loop.player_state
        menu = _menu({"two": 2, "four_to_three": 4}.get(change, 3))
        if change == "rollback":
            menu["revision"] = 2
        state.current_event_data = deepcopy(menu)
        assert db.save_game_progress(gid, state)
        previous = snapshots(gid)
        updated = deepcopy(menu)
        options = updated["options"]
        if change in ("drop_first", "four_to_three"):
            options.pop(0)
        elif change == "drop_last":
            options.pop()
        elif change == "reorder":
            options.reverse()
        elif change == "effects":
            options[0]["effects"] = {"mood": 6}
        elif change in ("body", "unrelated_id"):
            updated["event_description"] += "风又停了。"
            if change == "unrelated_id":
                updated["event_id"] = "evt_other"
        elif change == "rollback":
            updated["revision"] = 1
        elif change in ("replace", "advance", "new_id", "rebound"):
            options[0]["text"] = "等待商队返回"
            if change in ("new_id", "rebound"):
                updated["event_id"] = "evt_different"
            if change in ("advance", "rebound"):
                updated["revision"] += 1
        elif change == "same":
            options[0].pop("transition_text")
        state.current_event_data = updated

        def write():
            if store == "manual":
                assert db.create_save_point(gid, user, state, "出发前")
            elif store == "snapshot":
                db.save_state(gid, state)
            else:
                assert db.save_game_progress(gid, state)

        if change in ("two", "same", "advance", "rebound"):
            write()
            assert len(snapshots(gid)) == len(previous) + 1
            assert snapshot(gid, user)["current_event_data"] == updated
        else:
            with pytest.raises(StaleGameState, match="stale_event_revision"):
                write()
            assert snapshots(gid) == previous
            assert snapshot(gid, user)["current_event_data"] == menu
        assert state.current_event_data == updated
        assert not calls


@pytest.mark.parametrize("store", ["progress", "snapshot", "manual"])
@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("field", ["week", "current_round", "timeline_version"])
def test_legacy_weekly_slot_uses_the_same_coordinates_as_loading(store, initial, field):
    from src.database.models import Game, GameState, SessionLocal
    from src.game.daily_timeline import is_daily_timeline
    from src.game.state import PlayerState

    set_feature("daily_timeline_v2", False)
    db = get_game_db()
    with origin(day=None) as (loop, gid, user, calls):
        raw = loop.player_state.to_dict()
        raw["current_event_data"] = _menu()
        raw[field] = 2 if field == "timeline_version" else "0"
        with SessionLocal.begin() as session:
            row = session.query(GameState).filter_by(game_id=gid).one()
            if initial:
                session.get(Game, gid).initial_state = raw
                session.delete(row)
            else:
                row.state_json = raw
        source = snapshot(gid, user)
        state = PlayerState.from_dict(source)
        assert state.week == state.current_round == 0 and not is_daily_timeline(state)
        state.current_event_data["options"].reverse()
        with pytest.raises(StaleGameState, match="stale_event_revision"):
            if store == "manual":
                db.create_save_point(gid, user, state)
            elif store == "snapshot":
                db.save_state(gid, state)
            else:
                db.save_game_progress(gid, state)
        assert snapshot(gid, user)["current_event_data"] == raw["current_event_data"]
        assert len(snapshots(gid)) == int(not initial) and not calls
