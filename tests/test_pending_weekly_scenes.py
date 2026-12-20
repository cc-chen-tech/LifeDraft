"""A pending weekly illustration follows its owner into the calendar, never another draft."""

import json
from pathlib import Path
from threading import enumerate as active_threads
from typing import Any

import pytest
from fastapi import HTTPException
from requests import Response

from src.api.routers import images
from src.api.routers.gameplay.sse_helpers import persist_rewritten_current_event
from src.database.models import SceneImage
from src.database.singletons import get_game_db
from src.game.round.daily_choice_processor import DailyChoiceProcessor
from src.game.story_scene_version import mark_scene_replacement
from src.services.image.scene_source import SceneVersionConflict, saved_scene_state, scene_source
from src.services.image_service import ImageService
from tests import test_weekly_scene_versions as weekly
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import ORIGINAL, REWRITE
from tests.test_local_minimax_provider_contracts import MiniMaxLoopbackServer

picture_server = weekly.picture_server
publish_ready = weekly.publish_ready
legacy_mode = weekly.legacy_mode
local_delivery = weekly.local_delivery

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


def draw(service: ImageService, game: int, slot: tuple[int, int], body: str) -> SceneImage:
    scene = service.generate_round_scene_image(
        game_id=game,
        week=slot[0],
        round_number=slot[1],
        stage="event",
        story_text=body,
        character_settings={},
        player_name="于谦",
    )
    assert isinstance(scene, SceneImage)
    return scene


async def lookup(service: ImageService, game: int, user: int, index: int) -> dict[str, Any]:
    found = await images.get_round_scene_image(
        weekly.request(),
        game,
        index,
        index // 7,
        stage="event",
        lookup_only=True,
        db=service.db,
        user=user,
    )
    assert isinstance(found, dict)
    return found


def load_calendar(loop: Any, game: int, user: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
    loop.load_game(get_game_db().load_saved_game(game, user))
    assert loop.player_state._loaded_weekly_slot is not None


@pytest.mark.parametrize("slot,index", [((0, 0), 0), ((0, 1), 2), ((2, 2), 20)])
@pytest.mark.parametrize("edited", [False, True])
async def test_pending_weekly_scene_survives_load_save_and_choice(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
    publish_ready: weekly.Publish,
    monkeypatch: pytest.MonkeyPatch,
    slot: tuple[int, int],
    index: int,
    edited: bool,
) -> None:
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        state = loop.player_state
        state.week, state.current_round = slot
        assert db.save_game_progress(game, state)
        if edited:
            persist_rewritten_current_event(loop, game, REWRITE)
        row = draw(service, game, slot, REWRITE if edited else ORIGINAL)
        publish_ready(row, "pending.png")
        load_calendar(loop, game, user, monkeypatch)
        date = loop.player_state.timeline["current_date"]
        expected = dict(week=index // 7, round_number=index, day_index=index, story_date=date)
        for phase in ("load", "save", "choice"):
            if phase == "save":
                assert db.save_game_progress(game, loop.player_state)
                loop.load_game(db.load_saved_game(game, user))
                assert loop.player_state._loaded_weekly_slot is None
            if phase == "choice":
                DailyChoiceProcessor(
                    player_state_getter=lambda: loop.player_state,
                    current_event_getter=lambda: loop.current_event,
                    current_event_setter=lambda event: setattr(loop, "current_event", event),
                ).make_choice(
                    event_id=loop.current_event.event_id,
                    revision=loop.current_event.revision,
                    option_index=0,
                    persist_callback=lambda state: db.save_game_progress(game, state),
                )
                assert loop.player_state.day_history[-1]["day_index"] == index
            found = await lookup(service, game, user, index)
            listed = await images.get_all_round_scene_images(
                weekly.request(), game, db=service.db, user=user
            )
            frames = await weekly.replay_frames(service.db, game, user)
            assert listed["total"] == 1 and "pending.png" in frames
            for record in (found, listed["scenes"][0], json.loads(frames.removeprefix("data: "))):
                assert record["scene_id"] == row.scene_id
                assert {k: record[k] for k in expected} == expected, phase
            view = images._SceneReadView(service.db, game, user)
            assert view.physical_slot(index // 7, index) == slot
            assert view.source(*slot) == scene_source(saved_scene_state(service.db, game), *slot)
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize(
    "slot,index,change",
    [
        (slot, index, change)
        for slot, index in [((0, 0), 0), ((2, 1), 16)]
        for change in ("switch", "rewrite", "unkeyed", "wrong_date")
    ]
    + [((2, 1), 16, "duplicate"), ((0, 0), 0, "untrusted")],
)
async def test_pending_weekly_scene_never_follows_another_version(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
    publish_ready: weekly.Publish,
    monkeypatch: pytest.MonkeyPatch,
    slot: tuple[int, int],
    index: int,
    change: str,
) -> None:
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        state = loop.player_state
        state.week, state.current_round = slot
        assert db.save_game_progress(game, state)
        old = draw(service, game, slot, ORIGINAL)
        corrupt = {
            "unkeyed": {"source_key": None},
            "wrong_date": {"story_date": "1900-01-01", "day_index": index + 1},
            "duplicate": {"round_number": index, "day_index": index, "source_key": None},
        }.get(change)
        if isinstance(corrupt, dict):
            service.db.query(SceneImage).filter_by(scene_id=old.scene_id).update(corrupt)
            service.db.commit()
        publish_ready(old, "old.png")
        load_calendar(loop, game, user, monkeypatch)
        state = loop.player_state
        if change == "switch":
            state.current_event_data["event_id"] = "another-slot"
        elif change == "untrusted":
            loop.load_game(state.to_dict())
            assert loop.player_state._loaded_weekly_slot is None
        elif change in {"rewrite", "unkeyed"}:
            state.current_event_data.update(revision=2, event_description=REWRITE)
            mark_scene_replacement(state)
            assert db.save_game_progress(game, state)
        with pytest.raises(HTTPException) as missing:
            await lookup(service, game, user, index)
        assert missing.value.status_code == 404
        listed = await images.get_all_round_scene_images(
            weekly.request(), game, db=service.db, user=user
        )
        assert listed["total"] == 0
        assert "old.png" not in await weekly.replay_frames(service.db, game, user)
        if change == "duplicate":
            assert db.save_game_progress(game, state)
            fresh = draw(service, game, slot, ORIGINAL)
            found = await lookup(service, game, user, index)
            assert found["scene_id"] == fresh.scene_id != old.scene_id
            assert found["day_index"] == index and fresh.day_index is None
            assert old.day_index == index and old.round_number == index
            assert service.db.query(SceneImage).filter_by(game_id=game).count() == 2
        if change in {"rewrite", "unkeyed"}:
            with pytest.raises(SceneVersionConflict):
                draw(service, game, slot, ORIGINAL)
            revised = draw(service, game, slot, REWRITE)
            found = await lookup(service, game, user, index)
            assert found["scene_id"] == revised.scene_id
            assert found["day_index"] == index
            assert service.db.query(SceneImage).filter_by(game_id=game).count() == 1


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("resave", [False, True])
async def test_pending_scene_can_be_filled_without_a_duplicate(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
    monkeypatch: pytest.MonkeyPatch,
    resave: bool,
) -> None:
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.week, loop.player_state.current_round = 2, 1
        assert db.save_game_progress(game, loop.player_state)
        load_calendar(loop, game, user, monkeypatch)
        if resave:
            assert db.save_game_progress(game, loop.player_state)
        with pytest.raises(HTTPException) as status:
            await images.get_round_scene_image(
                weekly.request(),
                game,
                16,
                2,
                stage="event",
                db=service.db,
                user=user,
            )
        for worker in active_threads():
            if worker.name == f"scene-gen-{game}-2-1-event":
                worker.join(timeout=5)
                assert not worker.is_alive()
        assert status.value.status_code == 202
        assert db.save_game_progress(game, loop.player_state)
        row = service.db.query(SceneImage).filter_by(game_id=game).one()
        assert (int(row.week), int(row.round_number)) == (2, 1)
        found = await lookup(service, game, user, 16)
        assert found["round_number"] == found["day_index"] == 16
        assert found["story_date"] == loop.player_state.timeline["current_date"]
        assert len(picture_server.requests_seen) == 1


@pytest.mark.parametrize("rewrite", [False, True])
async def test_pending_scene_render_crossing_first_save_rechecks_version(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
    monkeypatch: pytest.MonkeyPatch,
    rewrite: bool,
) -> None:
    with weekly.weekly(tmp_path, picture_server, edited=False) as (game, user, loop, service):
        db = get_game_db()
        loop.player_state.week, loop.player_state.current_round = 2, 1
        assert db.save_game_progress(game, loop.player_state)

        def cross_first_save(response: Response, *args: Any, **kwargs: Any) -> None:
            if response.request.method != "POST":
                return
            load_calendar(loop, game, user, monkeypatch)
            if rewrite:
                loop.player_state.current_event_data.update(revision=2, event_description=REWRITE)
                mark_scene_replacement(loop.player_state)
            assert db.save_game_progress(game, loop.player_state)

        service.image_client.session.hooks["response"].append(cross_first_save)
        if rewrite:
            with pytest.raises(SceneVersionConflict):
                draw(service, game, (2, 1), ORIGINAL)
            assert not service.db.query(SceneImage).filter_by(game_id=game).count()
        else:
            scene = draw(service, game, (2, 1), ORIGINAL)
            found = await lookup(service, game, user, 16)
            assert found["scene_id"] == scene.scene_id
