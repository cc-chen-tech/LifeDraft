"""Use the same legacy coordinates for display, settlement and historical scenes."""

from contextlib import contextmanager

import pytest

from config.feature_flags import set_feature, reset_features
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.database.collection_snapshot import new_game_state
from src.database.models import SessionLocal
from src.game.pending_weekly_scene import pending_weekly_scene
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_regeneration_receipts import game_session, provider as receipt_provider
from tests.test_story_action_branch import REGULAR, action

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
provider = receipt_provider


@contextmanager
def raw_weekly_game(week, turn, *, settled=None, scheduled=None, convert=True):
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", True)
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    try:
        with game_session(False, revision=5) as (game, user, reload_session):
            raw = snapshots(game)[-1]
            for key, value in (("week", week), ("current_round", turn)):
                if value is None:
                    del raw[key]
                else:
                    raw[key] = value
            if settled:
                raw["round_history"] = [dict(
                    week=settled[0], round=settled[1], choice="查看粮道",
                    event_description="城头的灯还亮着。", story_continuation="城门开了。",
                )]
            if scheduled:
                raw["scheduled_events"] = [dict(
                    event="复诊", scheduled_week=scheduled[0], scheduled_round=scheduled[1],
                )]
            with SessionLocal.begin() as db:
                db.add(new_game_state(
                    db, game_id=game, week=int(float(week or 0)), age=raw["age"], state_json=raw,
                ))
            set_feature("daily_timeline_v2", convert)
            yield game, user, reload_session
    finally:
        reset_features()


@pytest.mark.parametrize("week,turn,day", [
    (None, None, 0), ("00", None, 0), (None, "1", 2),
    (" 2 ", "02", 20), ("2.0", "0.0", 14), (2, 1, 16),
])
@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("stream", [True, False])
async def test_legacy_coordinates_authorize_only_the_menu_shown(
    week, turn, day, provider, stream,
):
    calls, _, _ = provider
    with raw_weekly_game(week, turn) as (game, user, reload_session):
        before = snapshots(game)
        loop = reload_session().game_loop
        assert loop.player_state.timeline["day_index"] == day
        url = f"/api/games/{game}"
        async with client(user) as api:
            shown = await api.post(url + "/event-sync", json={})
            assert shown.status_code == 200 and not calls
            assert shown.json() == loop.current_event.model_dump()
            assert snapshots(game) == before
            path = url + ("/choice" if stream else "/choice-sync")
            result = await api.post(
                path, json=dict(action("choice"), revision=5),
                headers={"X-Story-Source-SHA256": story_source_digest(loop.current_event)},
            )
            assert result.status_code == 200
            if stream:
                assert "event: complete" in result.text
            loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)[-1]
            assert after["timeline"]["day_index"] == day + 1
            assert len(after["day_history"]) == 1
            assert pending_weekly_scene(after).day_index == day


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("week,turn", [(0, 0), (None, None), ("00", "0"), (2, 1)])
@pytest.mark.parametrize("history", [("0", "00"), (0, "0.0"), ("2", "01")])
@pytest.mark.parametrize("convert", [False, True])
def test_legacy_selection_is_not_offered_a_second_time(week, turn, provider, history, convert):
    calls, _, _ = provider
    with raw_weekly_game(week, turn, settled=history, convert=convert) as (game, _, reload_session):
        first = snapshots(game)
        loop = reload_session().game_loop
        same = (int(week or 0), int(turn or 0)) == tuple(int(float(n)) for n in history)
        assert (loop.current_event is None) == same
        assert (loop.player_state.current_event_data is None) == same
        assert len(loop.player_state.day_history) == int(convert)
        if same:
            assert pending_weekly_scene(loop.player_state.to_dict()) is None
        assert first == snapshots(game) and not calls


@pytest.mark.parametrize("convert", [True, False])
@pytest.mark.parametrize("week,turn", [("02", "01"), ("2.0", " 1 "), (None, "0"), (0, 0)])
def test_edit_uses_the_loaded_slot_and_refuses_a_different_one(week, turn, convert):
    from src.game.story_edit import StoryEditConflict, require_source_snapshot

    with raw_weekly_game(week, turn, convert=convert) as (game, _, reload_session):
        loop = reload_session().game_loop
        raw = snapshots(game)[-1]
        require_source_snapshot(loop.current_event, raw, loop.player_state)
        with pytest.raises(StoryEditConflict):
            require_source_snapshot(
                loop.current_event, dict(raw, current_round="2"), loop.player_state,
            )


@pytest.mark.parametrize("field", ["settled", "scheduled"])
@pytest.mark.parametrize("position", [(2.5, 1), (2, 1.5), (2.5, "1.0"), ("02.0", 1.5)])
async def test_fractional_legacy_dates_do_not_identify_a_settled_slot(field, position):
    from src.api.session_store import session_store
    from src.game.daily_timeline import weekly_slot

    with raw_weekly_game(2, 1, **{field: position}) as (game, user, reload_session):
        before = snapshots(game)
        session_store.remove(game, user)
        async with client(user) as api:
            assert (await api.get(f"/api/games/{game}")).status_code == 200
        loop = reload_session().game_loop
        player = loop.player_state
        assert weekly_slot(*position) is None
        assert loop.current_event is not None
        assert player.timeline["day_index"] == 16
        if field == "settled":
            assert player.day_history[0]["day_index"] == 16
        else:
            assert player.scheduled_events[0]["scheduled_date"] == player.timeline["current_date"]
        assert snapshots(game) == before
