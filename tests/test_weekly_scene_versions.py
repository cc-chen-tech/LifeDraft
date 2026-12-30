"""Legacy weekly media belongs to its saved event and, for results, its chosen outcome."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import enumerate as active_threads
from typing import Any

import pytest
from fastapi import HTTPException, Request
from requests import Response
from sqlalchemy.orm import Session

from config.settings import Settings, settings
from src.ai.image_client import ImageClient
from src.api.routers import images
from src.api.routers.gameplay.sse_helpers import persist_rewritten_current_event
from src.database.models import SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import migrate_legacy_state
from src.services.image.scene_source import SceneVersionConflict
from src.services.image_service import ImageService, SceneRedrawConflict
from src.services.image_storage import ImageStorageService
from tests import test_story_commit_boundaries as media
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import ORIGINAL, REWRITE, saved_story
from tests.test_local_minimax_provider_contracts import MiniMaxLoopbackServer

picture_server = media.picture_server
publish_ready = media.publish_ready
image_client: Callable[[MiniMaxLoopbackServer], ImageClient] = media.image_client
replay_frames: Callable[[Session, int, int], Awaitable[str]] = media.replay_frames
Publish = Callable[[SceneImage, str], dict[str, Any]]

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]

CHOICE = "沿旧道查访"
ENDING = "他在客栈找到了那名信使。"
OTHER_ENDING = "他到达寺庙时太阳已落山。"


@pytest.fixture(autouse=True)
def legacy_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # Load the legacy fixture before testing an explicit conversion.
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "false")


def request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/api/images/scene", "headers": []})


def complete(game_id: int, loop: Any) -> None:
    state = loop.player_state
    state.round_history.append(
        {
            "week": 0,
            "round": 0,
            "event_description": loop.current_event.event_description,
            "choice": CHOICE,
            "story_continuation": ENDING,
        }
    )
    state.current_event_data = None
    state.advance_round()
    loop.current_event = None
    assert get_game_db().save_game_progress(game_id, state)


@contextmanager
def weekly(
    tmp_path: Path, server: MiniMaxLoopbackServer, *, edited: bool = True
) -> Iterator[tuple[int, int, Any, ImageService]]:
    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story(daily=False) as (game_id, user_id, loop, _), SessionLocal() as db:
        if edited:
            persist_rewritten_current_event(loop, game_id, REWRITE)
        service = ImageService(db, image_client=image_client(server), storage_service=storage)
        yield game_id, user_id, loop, service


def render(service: ImageService, game_id: int, stage: str, text: str) -> SceneImage:
    scene = service.generate_round_scene_image(
        game_id=game_id,
        week=0,
        round_number=0,
        stage=stage,
        story_text=text,
        character_settings={},
        player_name="于谦",
    )
    assert isinstance(scene, SceneImage)
    return scene


@pytest.mark.parametrize("stage,settled", [("result", False), ("event", True), ("result", True)])
def test_queued_weekly_render_cannot_claim_new_story_key(
    tmp_path: Path, picture_server: MiniMaxLoopbackServer, stage: str, settled: bool
) -> None:
    with weekly(tmp_path, picture_server) as (game_id, _, loop, service):
        if settled:
            complete(game_id, loop)
        with pytest.raises(SceneVersionConflict):
            render(service, game_id, stage, ORIGINAL)
        assert not picture_server.requests_seen
        assert not service.db.query(SceneImage).count()


@pytest.mark.parametrize("edited", [True, False])
async def test_new_choice_hides_old_outcome_on_read_and_reconnect(
    edited: bool, tmp_path: Path, picture_server: MiniMaxLoopbackServer, publish_ready: Publish
) -> None:
    with weekly(tmp_path, picture_server, edited=edited) as (game_id, user_id, loop, service):
        body = REWRITE if edited else ORIGINAL
        complete(game_id, loop)
        event = render(service, game_id, "event", body)
        result = render(service, game_id, "result", body + "\n\n" + ENDING)
        publish_ready(event, "event.png")
        original_path = str(result.storage_path)
        publish_ready(result, "old-result.png")
        loop.player_state.round_history[0].update(
            choice="转道寺庙", story_continuation=OTHER_ENDING
        )
        assert get_game_db().save_game_progress(game_id, loop.player_state)

        frames = await replay_frames(service.db, game_id, user_id)
        assert "event.png" in frames and "old-result.png" not in frames
        listed = await images.get_all_round_scene_images(
            request(), game_id, db=service.db, user=user_id
        )
        assert [row["scene_id"] for row in listed["scenes"]] == [event.scene_id]
        with pytest.raises(HTTPException) as missing:
            await images.get_round_scene_image(
                request(),
                game_id,
                0,
                0,
                stage="result",
                lookup_only=True,
                db=service.db,
                user=user_id,
            )
        assert missing.value.status_code == 404
        text = body + "\n\n--- 选择后的故事发展 ---\n\n" + OTHER_ENDING
        new = render(service, game_id, "result", text)
        assert str(new.storage_path) != original_path
        with pytest.raises(SceneRedrawConflict):
            service.regenerate_round_scene_image(
                game_id=game_id,
                round_number=0,
                story_text=body + "\n\n" + ENDING,
                character_settings={},
                player_name="于谦",
                user_prompt="灯光",
                current_scene_id=int(new.scene_id),
            )


def test_result_rendered_during_different_choice_cannot_be_published(
    tmp_path: Path, picture_server: MiniMaxLoopbackServer
) -> None:
    with weekly(tmp_path, picture_server) as (game_id, _, loop, service):
        complete(game_id, loop)

        def replace_result(response: Response, *args: Any, **kwargs: Any) -> None:
            if response.request.method == "POST":
                loop.player_state.round_history[0]["story_continuation"] = OTHER_ENDING
                assert get_game_db().save_game_progress(game_id, loop.player_state)

        service.image_client.session.hooks["response"].append(replace_result)
        with pytest.raises(SceneVersionConflict):
            render(service, game_id, "result", REWRITE + "\n\n" + ENDING)
        assert len(picture_server.requests_seen) == 1
        assert not service.db.query(SceneImage).count()
        assert not any(p.is_file() for p in tmp_path.rglob("*"))


@pytest.mark.parametrize("resave", [False, True])
@pytest.mark.parametrize("edited", [False, True])
async def test_saved_weekly_scenes_survive_conversion_to_day_history(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
    publish_ready: Publish,
    resave: bool,
    edited: bool,
) -> None:
    with weekly(tmp_path, picture_server, edited=edited) as (game_id, user_id, loop, service):
        body = REWRITE if edited else " " + ORIGINAL + "\n"
        if not edited:
            loop.current_event.event_description = body
            loop.player_state.current_event_data["event_description"] = body
            assert get_game_db().save_game_progress(game_id, loop.player_state)
        event = render(service, game_id, "event", body)
        complete(game_id, loop)
        result = render(service, game_id, "result", body + "\n\n" + ENDING)
        publish_ready(event, "weekly-event.png")
        publish_ready(result, "weekly-result.png")
        loop.load_game(migrate_legacy_state(loop.player_state.to_dict()))
        if resave:
            assert get_game_db().save_game_progress(game_id, loop.player_state)
        listed = await images.get_all_round_scene_images(
            request(), game_id, db=service.db, user=user_id
        )
        assert {row["scene_id"] for row in listed["scenes"]} == {event.scene_id, result.scene_id}
        frames = await replay_frames(service.db, game_id, user_id)
        assert "weekly-event.png" in frames and "weekly-result.png" in frames


@pytest.fixture
def local_delivery(
    tmp_path: Path, picture_server: MiniMaxLoopbackServer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    # Count renders, with review tested separately against a multimodal endpoint.
    monkeypatch.setenv("MINIMAX_IMAGE_REVIEW_ENABLED", "false")
    monkeypatch.setattr(Settings, "IMAGE_API_KEY", "loopback-only")
    monkeypatch.setattr(Settings, "IMAGE_API_BASE_URL", picture_server.base_url)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    with images._scene_image_state_lock:
        original = set(images._scene_image_latest)
    try:
        yield
    finally:
        with images._scene_image_state_lock:
            for key in set(images._scene_image_latest) - original:
                images._scene_image_latest.pop(key, None)
                images._scene_image_published_at.pop(key, None)


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("stale", [True, False])
async def test_weekly_get_only_generates_the_just_settled_outcome(
    stale: bool, tmp_path: Path, picture_server: MiniMaxLoopbackServer
) -> None:
    with weekly(tmp_path, picture_server) as (game_id, user_id, loop, service):
        previous = dict(loop.player_state.current_event_data)
        complete(game_id, loop)
        if stale:
            loop.player_state.current_event_data = dict(
                previous, event_description="天光大亮，信使已经离开。"
            )
            assert get_game_db().save_game_progress(game_id, loop.player_state)
        with pytest.raises(HTTPException) as status:
            await images.get_round_scene_image(
                request(), game_id, 0, 0, stage="result", db=service.db, user=user_id
            )
        for worker in active_threads():
            if worker.name == f"scene-gen-{game_id}-0-0-result":
                worker.join(timeout=5)
                assert not worker.is_alive()
        if stale:
            assert status.value.status_code == 404
            assert not picture_server.requests_seen
            assert not service.db.query(SceneImage).count()
            return
        assert status.value.status_code == 202
        assert len(picture_server.requests_seen) == 1
        result = await images.get_round_scene_image(
            request(),
            game_id,
            0,
            0,
            stage="result",
            lookup_only=True,
            db=service.db,
            user=user_id,
        )
        frames = await replay_frames(service.db, game_id, user_id)
        assert "scene_image_ready" in frames and result["image_url"] in frames
        assert "_source_key" not in frames


@pytest.mark.parametrize("edited", [False, True])
async def test_migrated_history_can_generate_before_owner_resaves(
    edited: bool,
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
) -> None:
    with weekly(tmp_path, picture_server, edited=edited) as (game_id, user_id, loop, service):
        body = REWRITE if edited else ORIGINAL
        complete(game_id, loop)
        record = loop.player_state.round_history[0]
        record["story_continuation"] = "\n " + ENDING + " "
        assert get_game_db().save_game_progress(game_id, loop.player_state)
        loop.load_game(migrate_legacy_state(loop.player_state.to_dict()))
        displayed = body + "\n\n" + ENDING
        scene = service.generate_round_scene_image(
            game_id=game_id,
            week=0,
            round_number=0,
            stage="result",
            story_text=displayed,
            character_settings={},
            player_name="于谦",
            day_index=0,
            story_date=loop.player_state.day_history[0]["story_date"],
        )
        assert str(scene.storage_path)
        listed = await images.get_all_round_scene_images(
            request(), game_id, db=service.db, user=user_id
        )
        assert [row["scene_id"] for row in listed["scenes"]] == [scene.scene_id]


def test_redraw_after_rewind_must_match_a_reused_first_draft_scene(
    tmp_path: Path,
    picture_server: MiniMaxLoopbackServer,
) -> None:
    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story() as (game_id, _, loop, _), SessionLocal() as db:
        service = ImageService(
            db, image_client=image_client(picture_server), storage_service=storage
        )
        args: dict[str, Any] = dict(
            game_id=game_id, round_number=1, character_settings={}, player_name="于谦"
        )
        first = service.generate_round_scene_image(
            **args,
            week=0,
            stage="event",
            story_text=ORIGINAL,
        )
        first_id = int(first.scene_id)
        # A different choice led to another first draft for the same date. The
        # old story was never manually edited, so neither version has a marker.
        state = loop.player_state
        state.current_event_data.update(event_id="alternate-day", event_description=REWRITE)
        assert not state.scene_versions and get_game_db().save_game_progress(game_id, state)
        next_image = service.generate_round_scene_image(
            **args,
            week=0,
            stage="event",
            story_text=REWRITE,
        )
        assert next_image.scene_id == first_id and next_image.source_key
        seen = len(picture_server.requests_seen)
        with pytest.raises(SceneRedrawConflict):
            service.regenerate_round_scene_image(
                **args,
                current_scene_id=first_id,
                story_text=ORIGINAL,
                user_prompt="画一盏路灯。",
            )
        assert len(picture_server.requests_seen) == seen


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("kind", ["generate", "redraw", "unkeyed-redraw"])
async def test_direct_scene_mutations_reject_a_hidden_source_before_render(kind, picture_server):
    from src.api.routers.games import load_save_point
    from src.api.schemas import GenerateRoundSceneRequest, RegenerateRoundSceneRequest
    from src.api.session_store import session_store
    from tests.story_commit_fixture import OPTIONS_REPLY

    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, _), SessionLocal() as db:
        point = get_game_db().create_save_point(game_id, user_id, loop.player_state)
        rewound = kind != "unkeyed-redraw"
        if rewound:
            await media.rewrite_current(game_id, user_id)
        row = media.render_saved_scene(db, ImageStorageService(), game_id, REWRITE if rewound else ORIGINAL)
        if not rewound:
            row.source_key = None
            db.commit()
        scene_id, path = row.scene_id, row.storage_path
        if rewound:
            await load_save_point(point, user_id=user_id)
        active = session_store.get(game_id, user_id).game_loop
        try:
            assert active.current_event.event_description == ORIGINAL
            listed = await images.get_all_round_scene_images(request(), game_id, db=db, user=user_id)
            assert listed["total"] == int(not rewound)
            params = dict(
                game_id=game_id, round_number=1, story_text=REWRITE, player_name="于谦",
                story_date="1421-04-11", day_index=1,
            )
            with pytest.raises(HTTPException) as error:
                if kind == "generate":
                    generate = GenerateRoundSceneRequest(**params, week=0, stage="event")
                    await images.generate_round_scene_image(generate, db=db, user=user_id)
                else:
                    redraw = RegenerateRoundSceneRequest(**params, current_scene_id=scene_id, user_prompt="调整光线")
                    await images.regenerate_round_scene_image(redraw, db=db, user=user_id)
            assert error.value.status_code == 409
            db.expire_all()
            assert db.get(SceneImage, scene_id).storage_path == path
            assert not picture_server.requests_seen
        finally:
            if active is not loop:
                active.shutdown()


@pytest.mark.parametrize("daily", [True, False])
async def test_different_first_draft_in_same_slot_cannot_inherit_an_unkeyed_image(daily):
    with saved_story(daily=daily) as (game_id, user_id, loop, _), SessionLocal() as db:
        state = loop.player_state
        number = 1 if daily else 0
        scene_id = media.add_scene(game_id, day=number)
        if not daily:
            db.get(SceneImage, scene_id).day_index = None
            db.get(SceneImage, scene_id).story_date = None
            db.commit()
        assert (await images.get_all_round_scene_images(request(), game_id, db=db, user=user_id))["total"] == 1
        if not daily:
            # Establish an actual rewind. A generic writer must no longer
            # silently replace a visible first menu at revision one.
            from src.database.save_point_repository import SavePointRepository

            game = get_game_db()
            point = game.create_save_point(game_id, user_id, state)
            source, _ = SavePointRepository().select_save_point(point, user_id)
            assert game.save_game_progress(game_id, state, restore=source)
            assert state.save_branch and state.current_event_data["revision"] == 1
            assert (await images.get_all_round_scene_images(
                request(), game_id, db=db, user=user_id
            ))["total"] == 1
        state.current_event_data.update(event_id="another-branch", event_description=REWRITE)
        assert not state.scene_versions
        assert get_game_db().save_game_progress(game_id, state)
        assert (await images.get_all_round_scene_images(request(), game_id, db=db, user=user_id))["total"] == 0
        with pytest.raises(HTTPException) as missing:
            await images.get_round_scene_image(
                request(), game_id, number, 0, stage="event", lookup_only=True, db=db, user=user_id
            )
        assert missing.value.status_code == 404


@pytest.mark.usefixtures("local_delivery")
async def test_weekly_result_accepts_complete_sse_and_history_layouts_only(picture_server):
    import json

    from src.api.routers.gameplay.sse_helpers import stream_choice
    from src.api.schemas import GenerateRoundSceneRequest
    from src.api.session_store import session_store
    from tests.story_commit_fixture import PROSE

    post = ('{"summary":"信使进城。","issues":[],"should_retry":false,"event_concluded":true}', "stop")
    with saved_story((PROSE, "stop"), *([post] * 8), daily=False) as (game_id, user_id, loop, _), SessionLocal() as db:
        chunks = []
        async for frame in stream_choice(loop, 0, game_id, session=session_store.get(game_id, user_id)):
            if "event: story" in frame:
                chunks.append(json.loads(frame.split("data: ", 1)[1]))
            assert "event: error" not in frame
        assert chunks == [PROSE]
        params = dict(game_id=game_id, week=0, round_number=0, stage="result", player_name="于谦")
        for bad in (ORIGINAL, PROSE, ORIGINAL + "另一种结局。"):
            with pytest.raises(HTTPException) as error:
                await images.generate_round_scene_image(
                    GenerateRoundSceneRequest(**params, story_text=bad), db=db, user=user_id,
                )
            assert error.value.status_code == 409
        assert not picture_server.requests_seen
        ids = set()
        for separator in ("", "\n\n"):
            body = ORIGINAL + separator + "".join(chunks)
            scene = await images.generate_round_scene_image(
                GenerateRoundSceneRequest(**params, story_text=body), db=db, user=user_id,
            )
            ids.add(scene.scene_id)
        assert len(ids) == len(picture_server.requests_seen) == 1


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("key", ["direct", "alias", "empty"])
async def test_local_scene_bytes_follow_the_published_file_name(tmp_path, key):
    from tests.story_commit_fixture import OPTIONS_REPLY

    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, _, _), SessionLocal() as db:
        await media.rewrite_current(game_id, user_id)
        row = media.render_saved_scene(db, ImageStorageService(), game_id, REWRITE)
        path = tmp_path / row.storage_path
        if key == "empty":
            path.write_bytes(b"")
            with pytest.raises(HTTPException) as unavailable:
                await images.get_image_file(game_id, "round_scene", path.name, db=db, user=user_id)
            assert unavailable.value.status_code == 404
            return
        if key == "alias":
            alias = path.with_name("published.png")
            alias.symlink_to(path.resolve())
            row.storage_path = str(alias.relative_to(tmp_path))
            db.commit()
            with pytest.raises(HTTPException) as hidden:
                await images.get_image_file(game_id, "round_scene", path.name, db=db, user=user_id)
            assert hidden.value.status_code == 404
            path = alias
        response = await images.get_image_file(game_id, "round_scene", path.name, db=db, user=user_id)
        assert response.body == path.read_bytes()
        assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("absolute", [True, False, "moved", "different-root", "different-game"])
async def test_file_response_checks_owner_story_after_rewind(tmp_path, absolute):
    from src.api.routers.games import load_save_point
    from src.api.session_store import session_store
    from tests.story_commit_fixture import OPTIONS_REPLY

    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, _), SessionLocal() as db:
        point = get_game_db().create_save_point(game_id, user_id, loop.player_state)
        await media.rewrite_current(game_id, user_id)
        row = media.render_saved_scene(db, ImageStorageService(), game_id, REWRITE)
        relative = str(row.storage_path)
        if absolute:
            if absolute is True:
                row.storage_path = str(tmp_path / relative)
            elif absolute == "different-root":
                row.storage_path = f"/previous/location/other/images/{relative}"
            elif absolute == "different-game":
                row.storage_path = f"/previous/location/data/images/0/{relative.split('/', 1)[1]}"
            else:
                row.storage_path = f"/previous/location/data/images/{relative}"
            db.commit()
        filename = Path(row.storage_path).name
        if absolute in {"different-root", "different-game"}:
            with pytest.raises(HTTPException) as unavailable:
                await images.get_image_file(game_id, "round_scene", filename, db=db, user=user_id)
            assert unavailable.value.status_code == 404
            return
        service = ImageStorageService()
        assert service.get_image_url(str(row.storage_path), "local") == service.get_image_url(relative, "local")
        response = await images.get_image_file(game_id, "round_scene", filename, db=db, user=user_id)
        assert response.body
        await load_save_point(point, user_id=user_id)
        active = session_store.get(game_id, user_id).game_loop
        try:
            with pytest.raises(HTTPException) as error:
                await images.get_image_file(game_id, "round_scene", filename, db=db, user=user_id)
            assert error.value.status_code == 404
            assert response.headers["cache-control"] == "private, no-store"
        finally:
            active.shutdown()


@pytest.mark.parametrize("redraw", [True, False])
def test_session_replaced_while_image_is_rendered_cannot_publish(redraw, tmp_path, picture_server):
    from src.api.session_store import session_store
    from src.game.game_loop import GameLoop

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story() as (game_id, user_id, loop, _), SessionLocal() as db:
        before = None
        if redraw:
            row = media.render_saved_scene(db, storage, game_id, ORIGINAL)
            before = row.storage_path
        restored = GameLoop(language="zh", ai_generator=loop.ai_generator)
        rewound = loop.player_state.to_dict()
        rewound["current_event_data"]["event_description"] = REWRITE
        restored.load_game(rewound)
        client = image_client(picture_server)

        def switch_session(response, *args, **kwargs):
            if response.request.method == "POST":
                session_store.put(game_id, restored, user_id=user_id)

        client.session.hooks["response"].append(switch_session)
        service = ImageService(db, image_client=client, storage_service=storage)
        params = dict(
            game_id=game_id, round_number=1, story_text=ORIGINAL, player_name="于谦",
            character_settings={}, guard=images._scene_guard(db, game_id, user_id),
        )
        try:
            with pytest.raises(SceneVersionConflict):
                if redraw:
                    service.regenerate_round_scene_image(**params, current_scene_id=row.scene_id, user_prompt="添一盏灯")
                else:
                    service.generate_round_scene_image(**params, stage="event", week=0)
            db.expire_all()
            assert len(picture_server.requests_seen) == 1
            assert db.query(SceneImage).count() == int(redraw)
            if redraw:
                assert db.query(SceneImage).one().storage_path == before
            assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == int(redraw)
        finally:
            restored.shutdown()


@pytest.mark.usefixtures("local_delivery")
@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("invalid", [None, "story_date", "day_index", "whitespace"])
async def test_pending_migration_posts_use_display_date_and_original_image_slot(
    saved, invalid, monkeypatch, picture_server
):
    from src.api.schemas import GenerateRoundSceneRequest, RegenerateRoundSceneRequest

    with saved_story(daily=False) as (game_id, user_id, loop, _), SessionLocal() as db:
        game = get_game_db()
        body = "  \n" + ORIGINAL + "\r\n " if invalid == "whitespace" else ORIGINAL
        loop.player_state.current_event_data["event_description"] = body
        loop.current_event.event_description = body
        loop.player_state.week, loop.player_state.current_round = 2, 1
        assert game.save_game_progress(game_id, loop.player_state)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        loop.load_game(game.load_saved_game(game_id, user_id))
        if saved:
            assert game.save_game_progress(game_id, loop.player_state)
            loop.load_game(game.load_saved_game(game_id, user_id))
        date = loop.player_state.timeline["current_date"]
        params = dict(game_id=game_id, round_number=16, story_text=body, player_name="于谦")

        async def generate(story_date):
            req = GenerateRoundSceneRequest(**params, week=2, stage="event", story_date=story_date, day_index=16)
            return await images.generate_round_scene_image(req, db=db, user=user_id)

        async def redraw(scene_id, day):
            req = RegenerateRoundSceneRequest(
                **params, current_scene_id=scene_id, user_prompt="调整光线", day_index=day,
            )
            return await images.regenerate_round_scene_image(req, db=db, user=user_id)

        with pytest.raises(HTTPException) as wrong:
            await generate("1421-02-18")
        assert wrong.value.status_code == 409
        assert not picture_server.requests_seen
        original = await generate(date)
        with pytest.raises(HTTPException) as wrong:
            await redraw(original.scene_id, 17)
        assert wrong.value.status_code == 409 and len(picture_server.requests_seen) == 1
        if invalid in {"story_date", "day_index"}:
            bad_value = "1900-01-01" if invalid == "story_date" else 17
            db.query(SceneImage).filter_by(scene_id=original.scene_id).update({invalid: bad_value})
            db.commit()
            with pytest.raises(HTTPException) as stale:
                await redraw(original.scene_id, 16)
            assert stale.value.status_code == 409 and len(picture_server.requests_seen) == 1
        retry = await generate(date)
        revised = await redraw(original.scene_id, 16)
        for result in (original, retry, revised):
            assert (result.week, result.round_number, result.day_index, result.story_date) == (2, 16, 16, date)
            assert result.scene_id == original.scene_id
        row = db.query(SceneImage).one()
        assert (row.week, row.round_number) == (2, 1)
        assert row.story_date == date and row.day_index is None
        # The second first-draw reuses the prompt cache. Only the valid redraw hits the wire.
        assert len(picture_server.requests_seen) == 2


def test_incomplete_calendar_save_does_not_claim_an_arbitrary_art_slot():
    from src.database.state_repository import StateRepository

    with saved_story(daily=True) as (game_id, _, loop, _), SessionLocal() as db:
        payload = loop.player_state.to_dict()
        payload["timeline"].pop("day_index")
        StateRepository._protect_reused_scene_slot(db, game_id, payload)
        assert not payload.get("scene_versions")
