"""A scene worker may fill a missing card only while its recorded story is current."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from config.settings import settings
from src.ai.image_client import ImageClient
from src.ai.models import GameEvent
from src.api.services.save_point_preview import confirm_preview, open_preview
from src.api.session_store import session_store
from src.database.collection_snapshot import read_collection_images
from src.database.models import CollectionImageJob, GameState, Image, SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from src.game.round.illustration_service import RoundIllustrationService
from src.services.collection_image_jobs import ImageCommand
from src.services.image import scene_references
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts
from tests.story_commit_fixture import OPTIONS

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration


@pytest.fixture
def automatic_images():
    key = "AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES"
    overridden = key in vars(settings)
    previous = settings.AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES
    settings.AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES = True
    try:
        yield
    finally:
        if overridden:
            setattr(settings, key, previous)
        else:
            delattr(settings, key)


def _event(text, key):
    return GameEvent(
        event_description=text, options=OPTIONS, event_id=key, revision=1, story_date=""
    ).model_dump()


@pytest.mark.parametrize("slow_models", ["image-01"], indirect=True)
@pytest.mark.parametrize(
    "kind,name,mode",
    [
        (kind, name, mode)
        for kind, name in (("character", "友人"), ("item", "木盒"))
        for mode in ("initial", "restored", "legacy", "different", "same", "selected", "pending", "scene")
    ] + [("location", "古桥", mode) for mode in ("restored", "same")],
)
def test_automatic_publication(automatic_images, request, slow_models, kind, name, mode):
    started, release, expired = slow_models
    blocked = mode not in ("initial", "restored", "legacy")
    if not blocked:
        release.set()
    storage = ImageStorageService()
    database = get_game_db()
    with receipts.reader() as (game, user, _):
        state = session_store.get(game, user).game_loop.get_state()
        story = f"陆明在门口发现了{name}。"
        state.current_event_data = _event("陆明推开了木窗。" if mode == "different" else story, "old")
        selected = receipts.seed_image(game, kind, name) if mode == "scene" else None
        point = database.create_save_point(game, user, state)
        assert point
        if mode == "legacy":
            with SessionLocal.begin() as db:
                db.get(GameState, point).collection_images = None
        if mode == "different":
            state.current_event_data = _event(story, "new")
            # Replacing a published first menu requires a new click revision.
            # An ID change alone cannot distinguish the old bare choice index.
            with pytest.raises(StaleGameState, match="stale_event_revision"):
                database.save_game_progress(game, state)
            state.current_event_data["revision"] = 2
            assert database.save_game_progress(game, state)
        # Use a separate SQLite connection while the actual SDK call is in flight.
        engine = create_engine(SessionLocal.kw["bind"].url)
        previews = []

        def restore():
            preview = open_preview(point, user)
            previews.append(preview)
            assert confirm_preview(database, game, user, preview.preview.etag)
            assert preview.game_loop.get_state().save_branch

        def render():
            with Session(engine) as db:
                service = RoundIllustrationService(ImageClient(), storage, db)
                service._generate_round_illustration_sync(
                    game_id=game,
                    week=0,
                    round_number=0,
                    stage="event",
                    story_text=story,
                    player_name="陆明",
                    character_settings={"relationships": {"key_people": [{"name": "友人"}]}},
                    existing_images=[
                        {"entity_name": name, "image_type": kind, "image_id": selected}
                    ] if selected else [],
                    established_facts=[
                        {"category": "location", "subject": "古桥", "fact": "渡口的桥"},
                    ] + [
                        {"category": "item", "subject": "木盒", "fact": text}
                        for text in ("木盒放在桌上", "收好木盒", "轻叩木盒")
                    ],
                )

        try:
            if mode in ("restored", "legacy"):
                restore()
            with ThreadPoolExecutor(max_workers=1) as pool:
                worker = pool.submit(render)
                if blocked:
                    try:
                        assert started.wait(3)
                        if mode == "selected":
                            selected = receipts.seed_image(game, kind, name)
                        elif mode == "pending":
                            command = ImageCommand(game, user, kind, name)
                            with SessionLocal.begin() as db:
                                db.add(CollectionImageJob(
                                    job_id="manual", game_id=game, user_id=user, entity_type=kind,
                                    name=name, redraw=False, active_key=command.active_key(state),
                                    request_digest=command.digest(state),
                                ))
                        else:
                            restore()
                    finally:
                        release.set()
                worker.result(timeout=12)
            assert not expired.is_set()
            with SessionLocal() as db:
                images = db.query(Image).filter_by(game_id=game, image_type=kind, entity_name=name)
                ids = [row.image_id for row in images]
                frames = [row.referenced_images for row in db.query(SceneImage).filter_by(game_id=game)]
                if blocked:
                    assert ids == ([selected] if selected else [])
                    assert frames == []
                elif mode == "legacy":
                    assert not ids and frames == [[]]
                else:
                    assert len(ids) == 1
                    assert frames == [ids]
                actual = scene_references.collect(db, storage, game, story, "陆明")
                assert actual.ids == ids
            expected_calls = 1 if blocked or mode == "legacy" else 2
            assert len(request.node.stash[receipts._IMAGE_REQUESTS]["matches"]) == expected_calls
            state = session_store.get(game, user).game_loop.get_state()
            saved = database.create_save_point(game, user, state, "完成")
            assert saved
            with SessionLocal() as db:
                refs = read_collection_images(db.get(GameState, saved).collection_images)
                if mode == "legacy":
                    assert not refs
                else:
                    expected = [] if kind == "location" else ids
                    assert refs is not None and [ref.image_id for ref in refs] == expected
        finally:
            for preview in previews:
                preview.game_loop.shutdown()
                preview.game_loop.ai_generator.ai_client.client.close()
            engine.dispose()


@pytest.mark.parametrize("slow_models", ["image-01"], indirect=True)
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_delayed_scene_uses_queued_branch(automatic_images, request, slow_models, existing, late):
    from src.api.routers.gameplay import sse_helpers
    from src.services.image.scene_source import saved_scene_state, scene_source

    slow_models[1].set()
    with receipts.reader() as (game, user, _):
        loop = session_store.get(game, user).game_loop
        state = loop.get_state()
        story = "陆明在门口发现了友人。"
        state.current_event_data = _event(story, "old")
        state.character_settings = {"relationships": {"key_people": [{"name": "友人"}]}}
        event = GameEvent.model_validate(state.current_event_data)
        point = get_game_db().create_save_point(game, user, state)
        assert point
        job = sse_helpers.build_round_illustration_job(loop, game, event)
        preview = open_preview(point, user)
        try:
            assert confirm_preview(get_game_db(), game, user, preview.preview.etag)
            if not late:
                job = sse_helpers.build_round_illustration_job(preview.game_loop, game, event)
            assert job is not None
            if existing:
                with SessionLocal.begin() as db:
                    source = scene_source(saved_scene_state(db, game), 0, 0)
                    db.add(SceneImage(
                        game_id=game, week=0, round_number=0, stage="event", scene_description=story,
                        source_key=source.key, final_prompt="local", storage_path="existing",
                    ))
            sse_helpers._generate_round_illustration(job)
            sse_helpers.shutdown_sse_thread_pool(wait=True)
            count = len(request.node.stash[receipts._IMAGE_REQUESTS]["matches"])
            assert count == (0 if late else (1 if existing else 2))
            with SessionLocal() as db:
                ids = [row.image_id for row in db.query(Image).filter_by(game_id=game)]
                assert len(ids) == (0 if late else 1)
                refs = scene_references.collect(db, ImageStorageService(), game, story, "陆明")
                assert refs.ids == ids
        finally:
            preview.game_loop.shutdown()
            preview.game_loop.ai_generator.ai_client.client.close()


@pytest.mark.parametrize("slow_models", ["image-01"], indirect=True)
@pytest.mark.parametrize("retired", [True, False])
def test_cold_restore_keeps_its_original_branch(automatic_images, request, slow_models, retired):
    from queue import Queue
    from threading import current_thread

    from sqlalchemy import event

    from src.api.services.session_service import session_service

    slow_models[1].set()
    database = get_game_db()
    with receipts.reader() as (game, user, _):
        loop = session_store.get(game, user).game_loop
        state = loop.get_state()
        story = "陆明在门口发现了友人。"
        state.current_event_data = _event(story, "old")
        state.character_settings = {"relationships": {"key_people": [{"name": "友人"}]}}
        loop.current_event = GameEvent.model_validate(state.current_event_data)
        point = database.create_save_point(game, user, state)
        assert point
        saved = database.load_game_state(game)
        preview = open_preview(point, user)
        try:
            assert confirm_preview(database, game, user, preview.preview.etag)
            if not retired:
                loop = preview.game_loop
                saved = database.load_game_state(game)
            assert loop.current_event.event_description == story
            # The restore timer can pass its in-memory check just before the
            # branch changes. Observe the real image thread on SQLite checkout.
            engine = SessionLocal.kw["bind"]
            caller = current_thread()
            workers = Queue()

            def observe(*_args):
                if current_thread() is not caller:
                    workers.put(current_thread())

            event.listen(engine, "checkout", observe)
            try:
                session_service._check_and_generate_missing_illustrations(game, loop, saved)
                worker = workers.get(timeout=5)
                worker.join(timeout=10)
                assert not worker.is_alive()
            finally:
                event.remove(engine, "checkout", observe)
            assert len(request.node.stash[receipts._IMAGE_REQUESTS]["matches"]) == (0 if retired else 2)
            with SessionLocal() as db:
                ids = [row.image_id for row in db.query(Image).filter_by(game_id=game)]
                frames = [row.referenced_images for row in db.query(SceneImage).filter_by(game_id=game)]
                assert len(ids) == (0 if retired else 1)
                assert frames == ([] if retired else [ids])
        finally:
            preview.game_loop.shutdown()
            preview.game_loop.ai_generator.ai_client.client.close()
