"""A complete legacy menu shown on first load must settle against the same saved slot."""

from contextlib import contextmanager

import pytest

from config.feature_flags import reset_features, set_feature
from src.api.routers.gameplay.sse_helpers import shutdown_sse_thread_pool
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.daily_timeline import is_daily_timeline
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_regeneration_receipts import game_session, provider as receipt_provider
from tests.test_story_action_branch import REGULAR, action

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
SOURCE = "X-Story-Source-SHA256"
provider = receipt_provider


@contextmanager
def projected_menu(slot, *, saved=False, week=0):
    set_feature("daily_timeline_v2", False)
    set_feature("protect_narrative_candidates", True)
    shutdown_sse_thread_pool(wait=True, prevent_new_background_jobs=True)
    try:
        with game_session(False, revision=5) as (game, user, reload_session):
            db = get_game_db()
            loop = session_store.get(game, user).game_loop
            loop.player_state.week = week
            loop.player_state.current_round = slot
            old = loop.current_event.model_dump()
            assert not old["story_date"]
            assert db.save_game_progress(game, loop.player_state)
            set_feature("daily_timeline_v2", True)
            loop = reload_session().game_loop
            assert is_daily_timeline(loop.player_state)
            if saved:
                assert db.save_game_progress(game, loop.player_state)
                loop = reload_session().game_loop
            yield game, user, loop, old, reload_session
    finally:
        reset_features()


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("slot,day", [(0, 0), (1, 2), (2, 6)])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("saved", [False, True])
async def test_first_daily_click_and_replay_keep_one_story(
    provider, slot, day, signed, stream, saved,
):
    requests, _, _ = provider
    with projected_menu(slot, saved=saved) as (game, user, loop, old, reload_session):
        path = f"/api/games/{game}"
        before = snapshots(game)
        assert is_daily_timeline(before[-1]) == saved
        today = loop.player_state.timeline
        assert today["day_index"] == day
        async with client(user) as api:
            shown = await api.post(path + "/event-sync", json={})
            assert shown.status_code == 200 and not requests
            assert shown.json() == dict(old, story_date=today["current_date"])
            assert snapshots(game) == before
            headers = {SOURCE: story_source_digest(loop.current_event)} if signed else {}
            body = dict(action("choice"), revision=5)
            url = path + "/choice"
            result = await api.post(url if stream else url + "-sync", json=body, headers=headers)
            assert result.status_code == 200
            if stream:
                assert "event: complete" in result.text
            loop._daily_postprocessor.shutdown(wait=True)
            after, count = snapshots(game), len(requests)
            state = after[-1]
            assert is_daily_timeline(state)
            assert state["timeline"]["day_index"] == day + 1
            assert state["current_event_data"] is None
            assert len(state["day_history"]) == 1
            record = state["day_history"][0]
            assert record["choice"] == old["options"][0]["text"]
            assert record["event_description"] == old["event_description"]
            assert record["story_date"] == today["current_date"]
            assert record.get("choice_source_digest") == headers.get(SOURCE)
            assert loop.player_state._loaded_weekly_slot is None
            assert "pending_weekly" in state["scene_versions"]
            assert reload_session().game_loop.player_state.timeline["day_index"] == day + 1
            replay = await api.post(url + "-sync" if stream else url, json=body, headers=headers)
            assert replay.status_code == 200
            if not stream:
                assert "event: complete" in replay.text
            assert snapshots(game) == after and len(requests) == count


def _legacy_head(game, raw):
    from src.database.collection_snapshot import new_game_state
    from src.database.models import SessionLocal

    with SessionLocal.begin() as db:
        db.add(new_game_state(
            db, game_id=game, week=raw["week"], age=raw["age"], state_json=raw,
        ))


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", [
    "body", "options", "day", "history", "settled", "branch", "slot", "missing_load",
    "marked_daily", "newer", "later_write", "wrong_page",
])
async def test_rejected_projection_does_not_commit_or_adopt_another_day(
    provider, stream, change, request,
):
    from copy import deepcopy
    from sqlalchemy import event

    engine = request.getfixturevalue("db_engine")
    requests, _, _ = provider
    with projected_menu(1, week=2) as (game, user, loop, old, _):
        live = loop.player_state
        original = live.to_dict()
        assert live.timeline["day_index"] == 16
        before = snapshots(game)
        saved = deepcopy(before[-1])
        head = saved["current_event_data"]
        headers = {SOURCE: story_source_digest(loop.current_event)}
        if change == "body":
            head["event_description"] += "山下有一盏灯亮了。"
        elif change == "options":
            head["options"].reverse()
        elif change == "day":
            head["story_date"] = "1421-12-31"
        elif change == "history":
            saved["day_history"] = [{"day_index": 0, "choice": "已选"}]
        elif change == "settled":
            saved["round_history"] = [{"week": 2, "round": 1, "choice": "已选"}]
        elif change == "branch":
            saved["save_branch"] = "b" * 32
        elif change == "slot":
            saved["current_round"] = 2
        elif change == "missing_load":
            live._loaded_weekly_slot = None
        elif change == "marked_daily":
            saved["timeline_version"] = 2
        elif change == "newer":
            head["revision"] += 1
        elif change == "later_write":
            saved["life_vision"] += "，保留已经写入的改动"
        else:
            headers[SOURCE] = "0" * 64

        if change not in ("later_write", "wrong_page", "missing_load"):
            _legacy_head(game, saved)
            before = snapshots(game)
        writes = []

        def publish_before_lock(conn, cursor, statement, *args):
            if change == "later_write" and not writes and statement.startswith("UPDATE games SET updated_at = updated_at"):
                writes.append(True)
                _legacy_head(game, saved)

        async with client(user) as api:
            event.listen(engine, "before_cursor_execute", publish_before_lock)
            try:
                response = await api.post(
                    f"/api/games/{game}/choice" + ("" if stream else "-sync"),
                    json=dict(action("choice"), revision=5), headers=headers,
                )
            finally:
                event.remove(engine, "before_cursor_execute", publish_before_lock)
        if stream:
            assert response.status_code == 409 or "event: error" in response.text
            assert "event: story" not in response.text and "event: complete" not in response.text
        else:
            assert response.status_code == 409
        assert writes == ([True] if change == "later_write" else [])
        after = snapshots(game)
        assert after == (before + [saved] if writes else before)
        assert not requests and live.to_dict() == original and loop.current_event is not None
        if change != "missing_load":
            assert live._loaded_weekly_slot == (2, 1)
