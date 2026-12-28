"""Real save refusals and delayed scene publications at story replacement."""

from contextlib import contextmanager

import httpx
import pytest
from fastapi import HTTPException, Request

from src.ai.story_exceptions import GenerationFailureCode, StoryGenerationFailure
from src.api.deps import create_token
from src.api.main import app
from src.api.routers.gameplay.sse_helpers import (
    _run_daily_regeneration_operation,
    persist_rewritten_current_event,
)
from src.api.routers.images import get_all_round_scene_images, get_round_scene_image
from src.api.routers.story import rewrite_story
from src.api.schemas import RewriteStoryRequest
from src.api.services.event_generation_operation import EventGenerationKey
from src.api.session_store import GameLoopSession
from src.database.models import SceneImage, SessionLocal
from src.database.singletons import get_game_db
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_commit_fixture import (
    GENERATION,
    OPTIONS_REPLY,
    ORIGINAL,
    PROSE,
    REWRITE,
    saved_story,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


@contextmanager
def refuse_write(game_id, *, delete_scene=False):
    engine = SessionLocal.kw["bind"]
    assert engine.dialect.name == "sqlite" and type(game_id) is int
    target = "DELETE ON scene_images WHEN OLD" if delete_scene else "INSERT ON game_states WHEN NEW"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TRIGGER reject_write_{game_id} BEFORE {target}.game_id = {game_id} "
            "BEGIN SELECT RAISE(ABORT, 'controlled write refusal'); END"
        )
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER reject_write_{game_id}")


def add_scene(game_id, day=1):
    with SessionLocal() as db:
        scene = SceneImage(
            game_id=game_id,
            week=0,
            round_number=day,
            day_index=day,
            stage="event",
            story_date=f"1421-04-{10 + day}",
            scene_description="旧版城楼",
            final_prompt="",
            storage_path=f"old-{day}.png",
            storage_type="local",
        )
        db.add(scene)
        db.commit()
        return scene.scene_id


async def rewrite_current(game_id, user_id):
    return await rewrite_story(
        request=Request({"type": "http", "headers": []}),
        game_id=game_id,
        user_id=user_id,
        req=RewriteStoryRequest(
            full_story=ORIGINAL,
            segment_to_replace="他伫立着久久没有说话。",
            user_instruction="改成看舆图。",
            language="zh",
        ),
    )


@pytest.fixture
def publish_ready():
    from src.api.routers import images

    keys = []

    def publish(scene, url):
        event = dict(
            type="scene_image_ready",
            game_id=scene.game_id,
            week=scene.week,
            round_number=scene.round_number,
            stage=scene.stage,
            scene_id=scene.scene_id,
            image_url=url,
            _source_key=scene.source_key,
            _storage_path=scene.storage_path,
        )
        keys.append(
            images._get_event_key(
                scene.game_id, scene.week, scene.round_number, scene.stage, scene.source_key
            )
        )
        images._publish_scene_image_event(event)
        return event

    yield publish
    with images._scene_image_state_lock:
        for key in keys:
            images._scene_image_latest.pop(key, None)
            images._scene_image_published_at.pop(key, None)


async def replay_frames(db, game_id, user_id):
    from src.api.routers.images import scene_image_events

    stream = await scene_image_events(None, game_id, once=True, db=db, user=user_id)
    return "".join([frame async for frame in stream.body_iterator])


def test_failed_regeneration_never_replays_uncommitted_text():
    with saved_story(*GENERATION) as (game_id, user_id, loop, requests):
        session = GameLoopSession(loop, game_id, user_id)
        key = EventGenerationKey(
            game_id=game_id,
            week=0,
            round_number=1,
            stage="daily",
            resolved_mode="replace_current",
            base_event_id="tower",
            base_revision=1,
        )
        operation, start = session.event_generation.get_or_create_for_slot(key)
        assert start
        before = loop.current_event.model_dump()
        with refuse_write(game_id):
            _run_daily_regeneration_operation(operation, loop, game_id, session)
        view = operation.snapshot_after(-1)
        assert len(requests) == 3
        assert view.status == "failed" and view.failure["code"] == "PERSISTENCE_FAILED"
        assert view.chunks == () and view.result is None
        assert loop.current_event.model_dump() == before == loop.player_state.current_event_data
        assert get_game_db().load_saved_game(game_id, user_id)["current_event_data"] == before
        assert loop.player_state.resume_view is None


def test_legacy_rewrite_rejected_save_leaves_original_event_in_memory_and_on_disk():
    with saved_story(daily=False) as (game_id, user_id, loop, _):
        before = loop.current_event.model_dump()
        with refuse_write(game_id), pytest.raises(StoryGenerationFailure) as error:
            persist_rewritten_current_event(loop, game_id, REWRITE)
        assert error.value.failure_code == GenerationFailureCode.PERSISTENCE_FAILED
        assert loop.current_event.model_dump() == before == loop.player_state.current_event_data
        assert get_game_db().load_saved_game(game_id, user_id)["current_event_data"] == before

        persist_rewritten_current_event(loop, game_id, REWRITE)
        saved = get_game_db().load_saved_game(game_id, user_id)["current_event_data"]
        assert loop.current_event.revision == saved["revision"] == 2
        assert loop.current_event.event_description == saved["event_description"] == REWRITE


@pytest.mark.parametrize("daily", [True, False])
async def test_edit_keeps_saved_scene_versions_for_other_slots(daily):
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY, daily=daily) as (game_id, user_id, loop, calls):
        db = get_game_db()
        other = loop.player_state.model_copy(deep=True)
        other.scene_versions = {"9:63": "kept"}
        assert db.save_game_progress(game_id, other)
        assert loop.player_state.scene_versions == {}
        if daily:
            await rewrite_current(game_id, user_id)
            assert len(calls) == 2
            key = "0:1"
        else:
            persist_rewritten_current_event(loop, game_id, REWRITE)
            key = f"{other.week}:{other.current_round}"
        saved = db.load_saved_game(game_id, user_id)
        assert saved["current_event_data"]["event_description"] == REWRITE
        versions = saved["scene_versions"]
        assert versions == loop.player_state.scene_versions
        assert versions["9:63"] == "kept"
        assert len(versions[key]) == 64


@pytest.mark.parametrize("late", [False, True], ids=["delete-refused", "late-old-row"])
async def test_committed_rewrite_never_exposes_previous_scene(late):
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        previous = add_scene(game_id, day=0)
        if not late:
            add_scene(game_id)
        with refuse_write(game_id, delete_scene=True):
            result = await rewrite_current(game_id, user_id)
        if late:
            add_scene(game_id)
        assert len(requests) == 2
        assert result["event"]["revision"] == 2
        assert (
            get_game_db().load_saved_game(game_id, user_id)["current_event_data"][
                "event_description"
            ]
            == REWRITE
        )
        with SessionLocal() as db:
            with pytest.raises(HTTPException) as missing:
                await get_round_scene_image(
                    None,
                    game_id,
                    1,
                    week=0,
                    stage="event",
                    lookup_only=True,
                    db=db,
                    user=user_id,
                )
            assert missing.value.status_code == 404
            listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
            assert [scene["scene_id"] for scene in listed["scenes"]] == [previous]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("refused", [True, False])
async def test_weekly_regeneration_keeps_state_and_illustration_until_saved(stream, refused):
    from contextlib import nullcontext

    with saved_story(*GENERATION, daily=False) as (game_id, user_id, loop, requests):
        before = loop.current_event.model_dump()
        scene_id = add_scene(game_id, day=loop.player_state.current_round)
        with refuse_write(game_id) if refused else nullcontext():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": f"Bearer {create_token(user_id)}"},
            ) as client:
                url = f"/api/games/{game_id}/regenerate"
                response = (
                    await client.get(f"{url}-stream")
                    if stream
                    else await client.post(url, json={"language": "zh"})
                )
        assert len(requests) == 3
        saved = get_game_db().load_saved_game(game_id, user_id)["current_event_data"]
        assert loop.current_event.model_dump() == loop.player_state.current_event_data == saved
        if refused:
            assert saved == before
            assert PROSE not in response.text and "event: complete" not in response.text
            if stream:
                assert "PERSISTENCE_FAILED" in response.text
            else:
                assert response.status_code >= 500
            with SessionLocal() as db:
                assert db.get(SceneImage, scene_id) is not None
        else:
            assert saved["event_description"] == PROSE
            assert response.status_code == 200 and PROSE in response.text.replace("\\n", "\n")
            with SessionLocal() as db:
                listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
                assert listed["total"] == 0


def test_scene_source_migration_keeps_existing_rows_and_is_idempotent(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, inspect

    from scripts import migrate_daily_timeline_schema as migration
    from src.database import models

    legacy = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    monkeypatch.setattr(models, "engine", legacy)
    monkeypatch.setattr(migration, "engine", legacy)
    with legacy.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE scene_images (scene_id INTEGER PRIMARY KEY, "
            "game_id INTEGER, stage TEXT, storage_path TEXT)"
        )
        connection.exec_driver_sql("INSERT INTO scene_images VALUES (1, 7, 'event', 'old.png')")
    models.init_db()
    models.init_db()
    assert "source_key" in {item["name"] for item in inspect(legacy).get_columns("scene_images")}
    with legacy.begin() as connection:
        assert connection.exec_driver_sql(
            "SELECT storage_path, source_key FROM scene_images"
        ).one() == ("old.png", None)
        for statement in migration.pending_statements():
            connection.exec_driver_sql(statement)
    assert migration.pending_statements() == []
    # Simulate the last release after rollback. It still writes only the old columns.
    with legacy.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO scene_images (scene_id, game_id, stage, storage_path) VALUES (2, 8, 'result', 'rollback.png')"
        )
        connection.exec_driver_sql(
            "UPDATE scene_images SET storage_path = 'changed.png' WHERE scene_id = 1"
        )
        assert connection.exec_driver_sql(
            "SELECT storage_path, source_key FROM scene_images ORDER BY scene_id"
        ).all() == [
            ("changed.png", None),
            ("rollback.png", None),
        ]
    legacy.dispose()


def render_saved_scene(db, storage, game_id, text):
    from concurrent.futures import ThreadPoolExecutor

    from src.services.image.scene_prefetch import (
        DailyScene,
        PreparedScene,
        RenderedScene,
        scene_prefetch,
    )
    from src.services.image_service import ImageService
    from tests.test_local_minimax_provider_contracts import PNG_BYTES

    source = DailyScene(game_id, 1, "1421-04-11", text, {}, "于谦")
    prepared = PreparedScene(None, RenderedScene(PNG_BYTES, "舆图", "", []))
    with ThreadPoolExecutor(max_workers=1) as pool:
        scene_prefetch.submit(source, pool, lambda: prepared)
    try:
        return ImageService(db, storage_service=storage).generate_round_scene_image(
            game_id=game_id,
            round_number=1,
            week=0,
            stage="event",
            day_index=1,
            story_date=source.story_date,
            story_text=text,
            character_settings={},
            player_name="于谦",
        )
    finally:
        scene_prefetch.take(source, lambda: None)


async def test_scene_cannot_be_reused_across_revisions_even_after_deletion_refusal(
    tmp_path, publish_ready
):
    from src.services.image import ImageServiceError
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        with SessionLocal() as db:
            first = render_saved_scene(db, storage, game_id, ORIGINAL)
            old_path = first.storage_path
            old_key = first.source_key
            publish_ready(first, "old-url")
        with refuse_write(game_id, delete_scene=True):
            await rewrite_current(game_id, user_id)
            with SessionLocal() as db:
                frames = await replay_frames(db, game_id, user_id)
                assert "heartbeat" in frames and "old-url" not in frames
                with pytest.raises(ImageServiceError):
                    render_saved_scene(db, storage, game_id, ORIGINAL)
                updated = render_saved_scene(db, storage, game_id, REWRITE)
                assert old_key and updated.source_key != old_key
                assert updated.storage_path != old_path
                assert storage.get_image_data(updated.storage_path, "local")
                assert db.query(SceneImage).filter_by(game_id=game_id).count() == 1
                found = await get_round_scene_image(
                    None, game_id, 1, week=0, lookup_only=True, db=db, user=user_id
                )
                assert found["scene_id"] == updated.scene_id
                assert "source_key" not in found
                assert (
                    render_saved_scene(db, storage, game_id, REWRITE).storage_path
                    == updated.storage_path
                )


async def test_failed_rewrite_retains_readable_scene_and_original_prose():
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        original_scene = add_scene(game_id)
        with refuse_write(game_id), pytest.raises(HTTPException):
            await rewrite_current(game_id, user_id)
        assert len(requests) == 2 and loop.current_event.event_description == ORIGINAL
        with SessionLocal() as db:
            found = await get_round_scene_image(
                None, game_id, 1, week=0, lookup_only=True, db=db, user=user_id
            )
            assert found["scene_id"] == original_scene


@pytest.fixture
def picture_server(monkeypatch):
    from config.settings import settings
    from src.ai.image_generator import _image_cache
    from tests.test_local_minimax_provider_contracts import MiniMaxLoopbackServer

    monkeypatch.setattr(settings, "SCENE_ANALYZER_API_KEY", None)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    monkeypatch.setenv("MINIMAX_E2E_LOCAL_IMAGE", "false")
    _image_cache.clear()
    with MiniMaxLoopbackServer() as server:
        yield server
    _image_cache.clear()


def image_client(server):
    from src.ai.image_client import ImageClient

    return ImageClient(api_key="local-only", base_url=server.base_url, model="image-01")


@pytest.mark.parametrize("kind", ["first", "redraw", "legacy-worker"])
def test_replacement_during_image_provider_call_rejects_late_write(kind, picture_server, tmp_path):
    from src.game.daily_event_revision import rewrite_daily_event_atomically
    from src.game.round.illustration_service import RoundIllustrationService
    from src.services.image import ImageServiceError
    from src.services.image_service import ImageService
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    client = image_client(picture_server)
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):

        def replace_before_download(response, *args, **kwargs):
            if response.request.method == "POST":
                rewrite_daily_event_atomically(
                    loop,
                    full_story=ORIGINAL,
                    segment_to_replace="他伫立着久久没有说话。",
                    user_instruction="改成看舆图。",
                    language="zh",
                    persist_callback=lambda state: get_game_db().save_game_progress(game_id, state),
                )

        client.session.hooks["response"].append(replace_before_download)
        with SessionLocal() as db:
            service = ImageService(db, image_client=client, storage_service=storage)
            params = dict(
                game_id=game_id,
                round_number=1,
                story_text=ORIGINAL,
                character_settings={},
                player_name="于谦",
            )
            if kind == "redraw":
                existing = render_saved_scene(db, storage, game_id, ORIGINAL)
                initial_path = existing.storage_path
                original_bytes = storage.get_image_data(initial_path, "local")
                with pytest.raises(ImageServiceError):
                    service.regenerate_round_scene_image(
                        **params,
                        current_scene_id=existing.scene_id,
                        user_prompt="添一盏灯",
                    )
                db.expire_all()
                assert db.query(SceneImage).one().storage_path == initial_path
                assert storage.get_image_data(initial_path, "local") == original_bytes
            elif kind == "first":
                with pytest.raises(ImageServiceError):
                    service.generate_round_scene_image(
                        **params,
                        week=0,
                        stage="event",
                        story_date="1421-04-11",
                        day_index=1,
                    )
            else:
                RoundIllustrationService(client, storage, db).generate_round_illustration(
                    **params,
                    week=0,
                    stage="event",
                    existing_images=[],
                )
            assert loop.current_event.revision == 2
            assert len(requests) == 2 and len(picture_server.requests_seen) == 1
            assert db.query(SceneImage).count() == int(kind == "redraw")
            assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == int(kind == "redraw")


@pytest.mark.parametrize("redraw", [True, False])
def test_simultaneous_renders_keep_one_live_file_and_scene(
    monkeypatch, temp_db_file, picture_server, tmp_path, redraw
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from src.services.image_service import ImageService
    from src.services.image_storage import ImageStorageService

    monkeypatch.setitem(SessionLocal.kw, "bind", temp_db_file[0])
    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    both_rendering = Barrier(2)

    def wait_for_competitor(response, *args, **kwargs):
        if response.request.method == "POST":
            both_rendering.wait(timeout=5)

    def generate():
        client = image_client(picture_server)
        client.session.hooks["response"].append(wait_for_competitor)
        with SessionLocal() as db:
            from src.services.image_service import SceneRedrawConflict

            service = ImageService(db, image_client=client, storage_service=storage)
            params = dict(
                game_id=game_id,
                round_number=1,
                story_text=ORIGINAL,
                character_settings={},
                player_name="于谦",
            )
            if redraw:
                try:
                    scene = service.regenerate_round_scene_image(
                        **params, current_scene_id=scene_id, user_prompt="添一盏灯"
                    )
                except SceneRedrawConflict:
                    return None
            else:
                scene = service.generate_round_scene_image(
                    **params,
                    week=0,
                    stage="event",
                    day_index=1,
                    story_date="1421-04-11",
                )
            return scene.scene_id, scene.storage_path

    with saved_story() as (game_id, user_id, loop, requests), ThreadPoolExecutor(
        max_workers=2
    ) as pool:
        if redraw:
            with SessionLocal() as db:
                scene_id = render_saved_scene(db, storage, game_id, ORIGINAL).scene_id
        jobs = [pool.submit(generate) for _ in range(2)]
        results = [job.result(timeout=12) for job in jobs]
        assert len(picture_server.requests_seen) == 2
        assert results.count(None) == int(redraw)
        assert len(set(results)) == (2 if redraw else 1)
        with SessionLocal() as db:
            scene = db.query(SceneImage).one()
            assert [p for p in tmp_path.rglob("*") if p.is_file()] == [
                storage.get_full_path(scene.storage_path)
            ]


async def test_completed_day_keeps_its_rendered_scene_but_future_revisions_are_invisible(tmp_path):
    from src.game.daily_timeline import build_daily_timeline
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        previous = add_scene(game_id, day=0)
        before = loop.player_state.model_copy(deep=True)
        await rewrite_current(game_id, user_id)
        with SessionLocal() as db:
            updated_id = render_saved_scene(db, storage, game_id, REWRITE).scene_id
            assert get_game_db().save_game_progress(game_id, before)
            listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
            assert [s["scene_id"] for s in listed["scenes"]] == [previous]
            # Settling the accepted revision moves its event into day_history.
            state = loop.player_state
            state.day_history.append(dict(state.current_event_data, day_index=1))
            state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=2)
            state.current_event_data = None
            assert get_game_db().save_game_progress(game_id, state)
            listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
            assert {s["scene_id"] for s in listed["scenes"]} == {previous, updated_id}


async def test_redraw_makes_previous_ready_frame_unreplayable(
    picture_server, tmp_path, publish_ready
):
    from src.services.image_service import ImageService
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story() as (game_id, user_id, loop, requests), SessionLocal() as db:
        initial = render_saved_scene(db, storage, game_id, ORIGINAL)
        event = publish_ready(initial, "first-url")
        frames = await replay_frames(db, game_id, user_id)
        assert (
            "first-url" in frames and "_storage_path" not in frames and "_source_key" not in frames
        )
        service = ImageService(
            db, image_client=image_client(picture_server), storage_service=storage
        )
        updated = service.regenerate_round_scene_image(
            game_id=game_id,
            round_number=1,
            story_text=ORIGINAL,
            character_settings={},
            player_name="于谦",
            current_scene_id=initial.scene_id,
            user_prompt="添一盏灯",
        )
        assert event["_storage_path"] != updated.storage_path
        frames = await replay_frames(db, game_id, user_id)
        assert "heartbeat" in frames and "first-url" not in frames


def test_accepted_daily_regeneration_replays_one_committed_story():
    with saved_story(*GENERATION) as (game_id, user_id, loop, requests):
        session = GameLoopSession(loop, game_id, user_id)
        key = EventGenerationKey(
            game_id=game_id,
            week=0,
            round_number=1,
            stage="daily",
            resolved_mode="replace_current",
            base_event_id="tower",
            base_revision=1,
        )
        operation, start = session.event_generation.get_or_create_for_slot(key)
        assert start
        _run_daily_regeneration_operation(operation, loop, game_id, session)
        view = operation.snapshot_after(-1)
        saved = get_game_db().load_saved_game(game_id, user_id)
        assert view.status == "completed"
        assert view.chunks == ((0, saved["current_event_data"]["event_description"]),)
        assert view.result.event_description == PROSE
        assert not operation.snapshot_after(0).chunks


async def test_repeated_rewind_never_exposes_future_scene_in_gallery_lookup_or_sse(
    tmp_path, publish_ready
):
    from src.api.routers.games import load_save_point
    from src.api.session_store import session_store
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        point = get_game_db().create_save_point(game_id, user_id, loop.player_state)
        previous = add_scene(game_id, day=0)
        await rewrite_current(game_id, user_id)
        with SessionLocal() as db:
            latest = render_saved_scene(db, storage, game_id, REWRITE)
            publish_ready(latest, "future-url")
            for _ in range(2):
                restored = await load_save_point(point, user_id=user_id)
                active = session_store.get(game_id, user_id).game_loop
                try:
                    assert restored.current_event["event_description"] == ORIGINAL
                    assert (
                        get_game_db().load_saved_game(game_id, user_id)["current_event_data"][
                            "event_description"
                        ]
                        == REWRITE
                    )
                    listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
                    assert [s["scene_id"] for s in listed["scenes"]] == [previous]
                    with pytest.raises(HTTPException) as missing:
                        await get_round_scene_image(None, game_id, 1, week=0, db=db, user=user_id)
                    assert missing.value.status_code == 404
                    frames = await replay_frames(db, game_id, user_id)
                    assert "heartbeat" in frames and "future-url" not in frames
                finally:
                    active.shutdown()
            assert len(requests) == 2


async def test_reused_scene_id_rejects_previous_story_before_redraw(picture_server, tmp_path):
    from src.services.image_service import ImageService, SceneRedrawConflict
    from src.services.image_storage import ImageStorageService

    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story((REWRITE, "stop"), OPTIONS_REPLY) as (game_id, user_id, loop, requests):
        with SessionLocal() as db:
            initial_id = render_saved_scene(db, storage, game_id, ORIGINAL).scene_id
            with refuse_write(game_id, delete_scene=True):
                await rewrite_current(game_id, user_id)
            latest = render_saved_scene(db, storage, game_id, REWRITE)
            assert latest.scene_id == initial_id
            service = ImageService(
                db, image_client=image_client(picture_server), storage_service=storage
            )
            with pytest.raises(SceneRedrawConflict):
                service.regenerate_round_scene_image(
                    game_id=game_id,
                    round_number=1,
                    story_text=ORIGINAL,
                    character_settings={},
                    player_name="于谦",
                    current_scene_id=initial_id,
                    user_prompt="添一盏灯",
                )
            assert not picture_server.requests_seen


async def test_gallery_query_count_is_independent_of_day_count(db_engine):
    from sqlalchemy import event

    from src.game.daily_timeline import build_daily_timeline

    with saved_story() as (game_id, user_id, loop, requests), SessionLocal() as db:
        state = loop.player_state
        state.timeline = build_daily_timeline(start_date="1421-04-10", day_index=50)
        state.current_event_data = None
        for index in range(50):
            state.day_history.append(dict(day_index=index, event_description=PROSE))
            db.add(
                SceneImage(
                    game_id=game_id,
                    week=index // 7,
                    round_number=index,
                    day_index=index,
                    stage="event",
                    scene_description="旧版城楼",
                    final_prompt="",
                    storage_path=f"old-{index}.png",
                    storage_type="local",
                )
            )
        db.commit()
        assert get_game_db().save_game_progress(game_id, state)
        reads = []

        def count_statements(conn, cursor, statement, params, context, many):
            reads.append(statement)

        event.listen(db_engine, "before_cursor_execute", count_statements)
        try:
            listed = await get_all_round_scene_images(None, game_id, db=db, user=user_id)
            assert listed["total"] == 50
            assert len(reads) == 3
        finally:
            event.remove(db_engine, "before_cursor_execute", count_statements)


def test_other_process_replacing_story_during_cache_lookup_cannot_return_previous_image(
    monkeypatch, temp_db_file, tmp_path
):
    """No shared Session or Python lock between the old image reader and the new writer."""
    import json
    import subprocess
    import sys

    from sqlalchemy import event

    from src.game.story_scene_version import mark_scene_replacement
    from src.services.image.scene_source import SceneVersionConflict
    from src.services.image_storage import ImageStorageService

    engine, path = temp_db_file
    monkeypatch.setitem(SessionLocal.kw, "bind", engine)
    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    with saved_story() as (game_id, user_id, loop, requests), SessionLocal() as db:
        render_saved_scene(db, storage, game_id, ORIGINAL)
        candidate = loop.player_state.model_copy(deep=True)
        candidate.current_event_data.update(event_description=REWRITE, revision=2)
        mark_scene_replacement(candidate)
        published = False

        def publish_before_cache_select(conn, cursor, statement, params, context, many):
            nonlocal published
            if published or "FROM scene_images" not in statement:
                return
            published = True
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("INSERT INTO game_states (game_id, week, age, state_json) VALUES (?,0,25,?)",
               (int(sys.argv[2]), sys.stdin.read()))
""",
                    path,
                    str(game_id),
                ],
                text=True,
                input=json.dumps(candidate.to_dict()),
                timeout=8,
                check=True,
            )

        event.listen(engine, "before_cursor_execute", publish_before_cache_select)
        try:
            with pytest.raises(SceneVersionConflict):
                render_saved_scene(db, storage, game_id, ORIGINAL)
            assert published
            assert (
                get_game_db().load_saved_game(game_id, user_id)["current_event_data"]["revision"]
                == 2
            )
        finally:
            event.remove(engine, "before_cursor_execute", publish_before_cache_select)
