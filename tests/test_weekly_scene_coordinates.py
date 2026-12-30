"""Look up weekly art using exactly the slot used to load the owner's story."""

from threading import enumerate as active_threads

import pytest
from fastapi import HTTPException

from src.api.routers import images
from src.api.routers.gameplay.sse_helpers import persist_rewritten_current_event
from src.database.collection_snapshot import new_game_state
from src.database.models import SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.services.image.scene_source import scene_source
from tests import test_pending_weekly_scenes as pending
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import snapshots

weekly = pending.weekly
picture_server = weekly.picture_server
publish_ready = weekly.publish_ready
legacy_mode = weekly.legacy_mode
local_delivery = weekly.local_delivery
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


def store(game, raw):
    with SessionLocal.begin() as db:
        db.add(new_game_state(
            db, game_id=game, week=int(float(raw.get("week", 0))), age=raw["age"], state_json=raw,
        ))


def old_cursor(game, coords):
    raw = snapshots(game)[-1]
    for key, value in zip(("week", "current_round"), coords):
        if value is None:
            del raw[key]
        else:
            raw[key] = value
    store(game, raw)


POSITIONS = [
    ((2, 1), ("2", "1"), 16),
    ((2, 1), ("2.0", " 01 "), 16),
    ((0, 0), (None, None), 0),
    ((0, 1), (None, "1"), 2),
    ((2, 0), ("2.0", None), 14),
]


@pytest.mark.parametrize("slot,coords,index", POSITIONS)
@pytest.mark.parametrize("edited", [False, True])
async def test_read_original_picture_before_resaving(
    slot, coords, index, edited, tmp_path, picture_server, publish_ready, monkeypatch,
):
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.week, loop.player_state.current_round = slot
        assert db.save_game_progress(game, loop.player_state)
        if edited:
            persist_rewritten_current_event(loop, game, pending.REWRITE)
        row = pending.draw(service, game, slot, loop.current_event.event_description)
        publish_ready(row, "old-event.png")
        old_cursor(game, coords)
        before = snapshots(game)
        pending.load_calendar(loop, game, user, monkeypatch)
        for resaved in (False, True):
            if resaved:
                assert db.save_game_progress(game, loop.player_state)
                loop.load_game(db.load_saved_game(game, user))
            service.db.expire_all()
            found = await pending.lookup(service, game, user, index)
            listed = await images.get_all_round_scene_images(
                weekly.request(), game, db=service.db, user=user
            )
            assert listed["total"] == 1
            assert "old-event.png" in await weekly.replay_frames(service.db, game, user)
            for record in (found, listed["scenes"][0]):
                assert record["scene_id"] == row.scene_id
                assert record["day_index"] == record["round_number"] == index
                assert record["story_date"] == loop.player_state.timeline["current_date"]
            if not resaved:
                assert snapshots(game) == before
        assert len(picture_server.requests_seen) == 1


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("slot,coords,index", POSITIONS)
async def test_fill_once_on_original_slot(
    slot, coords, index, tmp_path, picture_server, monkeypatch,
):
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        loop.player_state.week, loop.player_state.current_round = slot
        assert get_game_db().save_game_progress(game, loop.player_state)
        old_cursor(game, coords)
        pending.load_calendar(loop, game, user, monkeypatch)
        with pytest.raises(HTTPException) as response:
            await images.get_round_scene_image(
                weekly.request(), game, index, index // 7, stage="event", db=service.db, user=user,
            )
        for worker in active_threads():
            if worker.name == f"scene-gen-{game}-{slot[0]}-{slot[1]}-event":
                worker.join(timeout=5)
                assert not worker.is_alive()
        assert response.value.status_code == 202
        row = service.db.query(SceneImage).filter_by(game_id=game).one()
        assert (row.week, row.round_number) == slot
        record = await pending.lookup(service, game, user, index)
        assert record["scene_id"] == row.scene_id and record["day_index"] == index
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize("coords", [("02", "1"), ("2.0", "01"), (2.0, 1.0)])
@pytest.mark.parametrize("resave", [False, True])
async def test_settled_weekly_pictures_keep_their_own_choice(
    coords, resave, tmp_path, picture_server, publish_ready, monkeypatch,
):
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.week, loop.player_state.current_round = (2, 1)
        assert db.save_game_progress(game, loop.player_state)
        event = pending.draw(service, game, (2, 1), pending.ORIGINAL)
        raw = snapshots(game)[-1]
        raw.update(current_event_data=None, current_round=2, round_history=[dict(
            week=2, round=1, event_description=pending.ORIGINAL, choice=weekly.CHOICE,
            story_continuation=weekly.ENDING,
        )])
        store(game, raw)
        result = service.generate_round_scene_image(
            game_id=game, week=2, round_number=1, stage="result", character_settings={},
            story_text=pending.ORIGINAL + "\n\n" + weekly.ENDING, player_name="于谦",
        )
        publish_ready(event, "loaded-event.png")
        publish_ready(result, "loaded-result.png")
        raw["round_history"][0].update(week=coords[0], round=coords[1])
        store(game, raw)
        pending.load_calendar(loop, game, user, monkeypatch)
        if resave:
            assert db.save_game_progress(game, loop.player_state)
            assert service._scene_date(event) == loop.player_state.day_history[0]["story_date"]
        listed = await images.get_all_round_scene_images(
            weekly.request(), game, db=service.db, user=user,
        )
        assert {r["scene_id"] for r in listed["scenes"]} == {event.scene_id, result.scene_id}
        frames = await weekly.replay_frames(service.db, game, user)
        assert "loaded-event.png" in frames and "loaded-result.png" in frames
        assert len(picture_server.requests_seen) == 2


@pytest.mark.parametrize("cursor", [
    {}, {"week": 2}, {"week": 2, "current_round": 1.5},
    {"week": 2.5, "current_round": 1}, {"week": "2.0", "current_round": None},
])
def test_partial_or_fractional_snapshot_does_not_grant_a_slot(cursor):
    raw = dict(cursor, current_event_data={"event_description": pending.ORIGINAL})
    for slot in ((0, 0), (2, 0), (2, 1)):
        assert not scene_source(raw, *slot).story_text


@pytest.mark.parametrize("coords", [(None, None), ("0", None), (None, 0), ("0", "00"), (0, 0)])
@pytest.mark.parametrize("rewrite", [False, True])
async def test_unkeyed_first_scene_is_only_kept_for_the_same_story(
    coords, rewrite, tmp_path, picture_server, publish_ready, monkeypatch,
):
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        row = pending.draw(service, game, (0, 0), pending.ORIGINAL)
        row.source_key = None
        service.db.commit()
        publish_ready(row, "unkeyed.png")
        old_cursor(game, coords)
        pending.load_calendar(loop, game, user, monkeypatch)
        assert (await pending.lookup(service, game, user, 0))["scene_id"] == row.scene_id
        if rewrite:
            loop.player_state.current_event_data.update(revision=9, event_description=pending.REWRITE)
        assert db.save_game_progress(game, loop.player_state)
        for reload in (False, True):
            if reload:
                loop.load_game(db.load_saved_game(game, user))
            service.db.expire_all()
            listed = await images.get_all_round_scene_images(
                weekly.request(), game, db=service.db, user=user,
            )
            assert listed["total"] == int(not rewrite)
            assert ("unkeyed.png" in await weekly.replay_frames(service.db, game, user)) != rewrite
            if rewrite:
                with pytest.raises(HTTPException) as missing:
                    await pending.lookup(service, game, user, 0)
                assert missing.value.status_code == 404
            else:
                assert (await pending.lookup(service, game, user, 0))["scene_id"] == row.scene_id
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize("slot,day", [((0, 0), 0), ((0, 1), 2), ((2, 1), 16)])
@pytest.mark.parametrize("binding", ["current", "edited", "retired", "untagged", "wrong_marker"])
@pytest.mark.parametrize("source", ["weekly", "daily", "answered", "answered_copy"])
async def test_an_unanswered_draft_cannot_lend_its_art_to_the_reader(
    slot, day, binding, source, tmp_path, picture_server, publish_ready, monkeypatch,
):
    from src.game.story_scene_version import scene_version_key

    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.week, loop.player_state.current_round = slot
        assert db.save_game_progress(game, loop.player_state)
        if binding == "edited":
            persist_rewritten_current_event(loop, game, pending.REWRITE)
        current = loop.current_event.event_description
        row = pending.draw(service, game, slot, current)
        raw = snapshots(game)[-1]
        old = "驿站拴着两匹白马。"
        answered = source in {"answered", "answered_copy"}
        history = "story_history" if answered else "round_history"
        raw[history] = [dict(week=str(slot[0]), round=f"{slot[1]}.0", event_description=old)]
        if binding == "untagged":
            row.source_key = None
        elif binding == "retired":
            row.source_key = scene_version_key({"event_description": old}, None)
        elif binding == "wrong_marker":
            stale = dict(raw["current_event_data"], revision=4, event_description=old)
            row.source_key = scene_version_key(stale, None)
            raw.setdefault("scene_versions", {})[f"{slot[0]}:{slot[1]}"] = row.source_key
        service.db.commit()
        publish_ready(row, "competing-draft.png")
        if source != "weekly":
            from src.game.daily_timeline import migrate_legacy_state

            # Prior releases projected the event but copied the old art tag,
            # without distinguishing same-position drafts.
            saved = migrate_legacy_state(raw)
            saved["scene_versions"] = dict(
                raw.get("scene_versions") or {}, pending_weekly=saved["scene_versions"]["pending_weekly"],
            )
            store(game, saved)
            loop.load_game(db.load_saved_game(game, user), resume_workers=False)
            assert loop.player_state._loaded_weekly_slot is None
        else:
            store(game, raw)
            pending.load_calendar(loop, game, user, monkeypatch)
        observations = []
        phases = ("load", "save", "choose", "reload")
        if answered:
            phases = ("choose", "load", "save", "reload")
        for phase in phases:
            if phase == "save":
                assert db.save_game_progress(game, loop.player_state)
            if phase in ("save", "reload"):
                loop.load_game(db.load_saved_game(game, user), resume_workers=False)
            if phase == "choose":
                pending.DailyChoiceProcessor(
                    player_state_getter=lambda: loop.player_state,
                    current_event_getter=lambda: loop.current_event,
                    current_event_setter=lambda event: setattr(loop, "current_event", event),
                ).make_choice(
                    event_id=loop.current_event.event_id,
                    revision=loop.current_event.revision,
                    option_index=0,
                    persist_callback=lambda state: db.save_game_progress(game, state),
                )
                assert loop.player_state.day_history[-1]["event_description"] == current
                assert loop.player_state.replaced_weekly_records[-1]["record"]["event_description"] == old
                if answered:
                    # Prior releases kept the unchosen alternative in story_history
                    # alongside the chosen calendar day and its original art marker.
                    legacy = snapshots(game)[-1]
                    legacy.pop("replaced_weekly_records")
                    legacy["story_history"] = raw["story_history"]
                    if source == "answered_copy":
                        chosen = legacy["day_history"][-1]
                        legacy["decision_history"] = [dict(
                            week=slot[0], round=slot[1], event_description=current, choice=chosen["choice"],
                        )]
                        if not slot[1]:
                            legacy["decision_history"][0].pop("round")
                    legacy["scene_versions"] = saved["scene_versions"]
                    store(game, legacy)
                    loop.load_game(db.load_saved_game(game, user), resume_workers=False)
            service.db.expire_all()
            try:
                hit = await pending.lookup(service, game, user, day)
            except HTTPException as error:
                assert error.status_code == 404
                observations.append(None)
            else:
                observations.append(hit["scene_id"])
        expected = row.scene_id if binding in ("current", "edited") else None
        assert observations == [expected] * 4
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize("slot,day", [((0, 0), 0), ((2, 1), 16)])
@pytest.mark.parametrize("mode", ["menu", "earlier_menu", "conflict", "replacement", "wrong_marker"])
async def test_weekly_art_source_tracks_prose_across_menu_revisions(
    slot, day, mode, tmp_path, picture_server, publish_ready, monkeypatch,
):
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        state = loop.player_state
        state.week, state.current_round = slot
        assert db.save_game_progress(game, state)
        persist_rewritten_current_event(loop, game, pending.REWRITE)
        state = loop.player_state
        row = pending.draw(service, game, slot, pending.REWRITE)
        publish_ready(row, "edited-before-menu.png")
        original = snapshots(game)[-1]
        assert scene_source(original, *slot).key == row.source_key
        if mode == "earlier_menu":
            # The previous publisher kept the event id while incrementing the menu.
            original["current_event_data"]["revision"] += 1
            store(game, original)
        else:
            for _ in range(3):
                event = state.current_event_data
                previous = event["options"]
                state.current_event_data = dict(event, options=[])
                assert db.save_game_progress(game, state)
                state.current_event_data = dict(event, options=previous, revision=event["revision"] + 1)
                assert db.save_game_progress(game, state)
                assert scene_source(snapshots(game)[-1], *slot).key == row.source_key
        raw = snapshots(game)[-1]
        if mode in ("replacement", "wrong_marker"):
            # A marker inherited by a different body cannot authorize the old picture,
            # including when no copy of that body survives in weekly history.
            raw["current_event_data"]["event_description"] = pending.ORIGINAL
            if mode == "wrong_marker":
                raw["current_event_data"]["revision"] += 1
        if mode in ("conflict", "earlier_menu"):
            raw["story_history"] = [dict(week=slot[0], round=slot[1], event_description=pending.ORIGINAL)]
        store(game, raw)
        keep = mode not in ("replacement", "wrong_marker")
        assert (scene_source(raw, *slot).key == row.source_key) == keep
        pending.load_calendar(loop, game, user, monkeypatch)
        for resave in (False, True):
            if resave:
                assert db.save_game_progress(game, loop.player_state)
                loop.load_game(db.load_saved_game(game, user), resume_workers=False)
            service.db.expire_all()
            if keep:
                assert (await pending.lookup(service, game, user, day))["scene_id"] == row.scene_id
            else:
                with pytest.raises(HTTPException) as gone:
                    await pending.lookup(service, game, user, day)
                assert gone.value.status_code == 404
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize("damage", ["swap_id", "jump", "not_menu", "retired", "normal"])
def test_direct_save_cannot_link_a_picture_to_an_unrelated_identity(
    damage, tmp_path, picture_server,
):
    with weekly.weekly(tmp_path, picture_server) as (game, _, loop, _):
        state = loop.player_state
        db = get_game_db()
        original = snapshots(game)[-1]
        event = original["current_event_data"]
        previous_key = original["scene_versions"]["0:0"]
        if damage != "not_menu":
            state.current_event_data = dict(event, options=[])
            assert db.save_game_progress(game, state)
        updated = dict(event, revision=event["revision"] + (3 if damage in {"not_menu", "jump"} else 1))
        if damage == "swap_id":
            updated["event_id"] = "different-event"
        if damage == "retired":
            updated["event_description"] = pending.ORIGINAL
        state.current_event_data = updated
        assert db.save_game_progress(game, state)
        latest = snapshots(game)[-1]
        assert (scene_source(latest, 0, 0).key == previous_key) == (damage == "normal")
        if damage != "normal":
            assert not latest["scene_versions"].get("weekly_menu_art")


@pytest.mark.parametrize("source", ["single", "repeated", "branch", "position", "changed", "missing", "no_attempt", "broken_chain"])
@pytest.mark.parametrize("already_daily", [False, True])
async def test_legacy_new_id_needs_a_same_branch_menu_repair_to_keep_art(
    source, already_daily, tmp_path, picture_server, publish_ready, monkeypatch,
):
    from src.game.daily_timeline import migrate_legacy_state

    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.current_round = 1
        assert db.save_game_progress(game, loop.player_state)
        persist_rewritten_current_event(loop, game, pending.REWRITE)
        picture = pending.draw(service, game, (0, 1), pending.REWRITE)
        publish_ready(picture, "before-identity-change.png")
        start = snapshots(game)[-1]
        event = start["current_event_data"]
        original_versions = start["scene_versions"]
        assert original_versions["0:1"] == picture.source_key
        for turn in range(3 if source in ("repeated", "broken_chain") else 1):
            pending_menu = dict(start, current_event_data=dict(event, options=[]))
            if source == "branch":
                pending_menu["save_branch"] = "other-save"
            if source == "position":
                pending_menu["current_round"] = 2
            if source != "missing":
                store(game, pending_menu)
                if source != "no_attempt":
                    store(game, dict(pending_menu, resume_view={"phase": "generating"}))
            if source == "broken_chain" and turn == 1:
                store(game, dict(pending_menu, current_round=0))
            event = dict(event, event_id=f"evt_{turn:032x}", revision=1)
            if source == "changed":
                event["event_description"] = pending.ORIGINAL
            stored = dict(start, current_event_data=event)
            store(game, stored)
        if already_daily:
            calendar = migrate_legacy_state(stored)
            calendar["scene_versions"] = dict(
                original_versions, pending_weekly=calendar["scene_versions"]["pending_weekly"],
            )
            store(game, calendar)
        before = snapshots(game)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        for resave in (False, True):
            if resave:
                assert db.save_game_progress(game, loop.player_state)
            loop.load_game(db.load_saved_game(game, user), resume_workers=False)
            service.db.expire_all()
            if source in ("single", "repeated"):
                from src.api.routers.gameplay.sse_helpers import _daily_choice_snapshot
                from src.api.services.generation_snapshot import _saved_state

                assert (await pending.lookup(service, game, user, 2))["scene_id"] == picture.scene_id
                with SessionLocal() as read:
                    locked = _saved_state(read, game)
                active = loop.current_event
                _, choice = _daily_choice_snapshot(loop, game, active, active.event_id)
                for projection in (locked, choice):
                    assert scene_source(projection.to_dict(), 0, 1).key == picture.source_key
            else:
                with pytest.raises(HTTPException) as gone:
                    await pending.lookup(service, game, user, 2)
                assert gone.value.status_code == 404
            if not resave:
                assert snapshots(game) == before
        assert len(picture_server.requests_seen) == 1
