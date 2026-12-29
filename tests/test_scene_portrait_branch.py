"""Use real scene adapters, SQLite and loopback SDK serialization after a rewind."""

import base64

import pytest

from src.ai.image_client import ImageClient
from src.ai.models import GameEvent
from src.api.session_store import session_store
from src.database.models import GameState, Image, PortraitSelection, SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.round.illustration_service import RoundIllustrationService
from src.services.image import ImageService as ModularImageService
from src.services.image import scene_references
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts
from tests.story_commit_fixture import OPTIONS, saved_event_origin
from tests.test_collection_snapshot_restore import confirm
from tests.test_h3_scene_references import photo

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration
STORY = "陆明站在窗前，晨光照在他的肩膀上。"


def _picture(db, storage, game, shade, *, hero=True):
    path = f"{game}/character/portrait-{shade}.png"
    storage.get_full_path(path).parent.mkdir(parents=True, exist_ok=True)
    storage.get_full_path(path).write_bytes(photo(shade))
    row = Image(
        game_id=game, image_type="character", entity_key="player_main" if hero else "npc_友人",
        entity_name="陆明" if hero else "友人", is_active=True, is_primary=hero,
        storage_path=path, storage_type="local", prompt_text="synthetic",
    )
    db.add(row)
    db.flush()
    return row.image_id


def _legacy_branch(game, image_id, published):
    from src.database.collection_snapshot import record_publication

    with SessionLocal.begin() as db:
        head = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        head.state_json = {**head.state_json, "save_branch": "restored"}
        head.collection_images = None
        assert "_collection_rewind" not in head.state_json
        if published:
            record_publication(db.get(Image, image_id), "restored")


def _timeline(game, user, case, daily, storage):
    database = get_game_db()
    state = session_store.get(game, user).game_loop.get_state()
    if daily:
        state.timeline_version = 2
        state.timeline = build_daily_timeline(start_date="2026-08-01", day_index=0)
    state.current_event_data = GameEvent(
        event_description=STORY, options=OPTIONS, event_id="window", revision=1,
        story_date="2026-08-01" if daily else "",
    ).model_dump()
    selected = None
    if case in ("picked", "live"):
        with SessionLocal.begin() as db:
            selected = _picture(db, storage, game, 24)
            db.add(PortraitSelection(game_id=game, image_id=selected, is_user_selected=True))
    point = database.create_save_point(game, user, state)
    assert point
    with SessionLocal.begin() as db:
        if case == "unknown":
            db.get(GameState, point).collection_images = None
        later = _picture(db, storage, game, 215, hero=case != "npc")
        if case not in ("live", "npc"):
            db.merge(PortraitSelection(game_id=game, image_id=later, is_user_selected=True))
    assert database.create_save_point(game, user, state)
    if case in ("legacy", "published"):
        from src.services.portrait_selection import selected_portrait

        published = case == "published"
        _legacy_branch(game, later, published)
        with SessionLocal() as db:
            assert selected_portrait(db, game).image_id == later
        return later if published else None, later
    if case not in ("live", "npc"):
        confirm(game, user, point)
    return selected, later


@pytest.mark.parametrize("slow_models", ["image-01", "MiniMax-H3-Image"], indirect=True)
@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("case", ["unknown", "empty", "picked", "live", "npc", "legacy", "published"])
def test_scene_never_uses_a_retracted_or_unchosen_character(request, slow_models, daily, case):
    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        selected, later = _timeline(game, user, case, daily, storage)
        with SessionLocal() as db:
            client = ImageClient()
            args = dict(
                game_id=game, week=0, round_number=0, stage="event", player_name="陆明",
                character_settings={}, story_text=STORY,
            )
            sent = request.node.stash[receipts._IMAGE_REQUESTS]
            probe = photo(24 if selected and selected != later else 215)
            if daily:
                service = ImageService(db, client, storage)
                expected = service._compress_reference_image(probe)
                sent["expected"] = base64.b64encode(expected).decode("ascii")
                service.generate_round_scene_image(**args, player_image_id=later, story_date="2026-08-01", day_index=0)
            else:
                service = RoundIllustrationService(client, storage, db)
                expected = (
                    scene_references.preview(probe) if scene_references.uses_h3(client)
                    else service._compress_reference_image(probe)
                )
                sent["expected"] = base64.b64encode(expected).decode("ascii")
                images = db.query(Image).filter_by(game_id=game).order_by(Image.image_id.desc()).all()
                service._generate_round_illustration_sync(**args, existing_images=[
                    {"image_id": row.image_id, "entity_name": row.entity_name, "image_type": row.image_type,
                     "entity_key": row.entity_key} for row in images
                ])
            scene = db.query(SceneImage).filter_by(game_id=game, round_number=0).one()
            assert scene.referenced_images == ([selected] if selected else [])
            assert sent["matches"] == [bool(selected)]


@pytest.mark.parametrize("facade", [ImageService, ModularImageService])
@pytest.mark.parametrize("case", ["unknown", "live", "picked", "legacy", "published"])
def test_both_scene_adapters_reject_a_stale_explicit_portrait(slow_models, facade, case):
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        selected, later = _timeline(game, user, case, False, storage)
        with SessionLocal() as db:
            uri, image_id = facade(db, ImageClient(), storage)._get_player_image_base64(game, later)
            assert image_id == selected
            assert bool(uri) == bool(selected)


@pytest.mark.parametrize("legacy", [False, True], ids=["confirmed", "legacy"])
@pytest.mark.parametrize("known", [False, True])
def test_named_scene_actor_needs_its_own_branch_proof(slow_models, known, legacy):
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        database = get_game_db()
        state = session_store.get(game, user).game_loop.get_state()
        with SessionLocal.begin() as db:
            npc = _picture(db, storage, game, 115, hero=False)
        if legacy:
            _legacy_branch(game, npc, known)
        else:
            point = database.create_save_point(game, user, state)
            assert point
            if not known:
                with SessionLocal.begin() as db:
                    db.get(GameState, point).collection_images = None
            assert database.create_save_point(game, user, state)
            confirm(game, user, point)
        with SessionLocal() as db:
            refs = scene_references.collect(db, storage, game, "友人走进房间。", "陆明")
            assert refs.ids == ([npc] if known else [])
            image = {"image_id": npc, "image_type": "character", "entity_name": "友人", "entity_key": "npc_友人"}
            service = RoundIllustrationService(ImageClient(), storage, db)
            assert bool(service._get_image_url_as_base64(image, game)) == known


@pytest.mark.parametrize("case", ["legacy", "unknown"])
@pytest.mark.parametrize("name", ["陆明", "友人"])
def test_unknown_rewound_identity_never_triggers_automatic_portrait_generation(slow_models, name, case):
    started, release, _ = slow_models
    release.set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        _timeline(game, user, case, False, storage)
        with SessionLocal() as db:
            service = RoundIllustrationService(ImageClient(), storage, db)
            result = service._generate_entity_image(
                game, name, "character", "青衣", "宋代", origin=saved_event_origin(db, game)
            )
            assert not started.is_set()
            assert result is None


@pytest.mark.parametrize("hero", [True, False])
@pytest.mark.parametrize("field", ["metadata_json", "created_at"])
def test_an_undecodable_character_is_omitted_from_scene_references(slow_models, hero, field):
    storage = ImageStorageService()
    with receipts.reader() as (game, _, _):
        with SessionLocal.begin() as db:
            key = _picture(db, storage, game, 25, hero=hero)
            db.connection().exec_driver_sql(
                f"UPDATE images SET {field}=CAST(X'FF' AS TEXT) WHERE image_id=?", (key,)
            )
        with SessionLocal() as db:
            assert scene_references.collect(db, storage, game, "友人走进房间。", "陆明").ids == []
            if hero:
                for facade in (ImageService, ModularImageService):
                    service = facade(db, ImageClient(), storage)
                    assert service._get_player_image_base64(game, key) == (None, None)


@pytest.mark.parametrize("slot", [True, False])
def test_explicit_id_cannot_promote_an_unselected_candidate(slow_models, slot):
    from tests.test_portrait_rewind_branch import completed_batch

    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        if slot:
            _, _, key = completed_batch(storage.local_path, user, game)
        with SessionLocal.begin() as db:
            if slot:
                db.delete(db.get(PortraitSelection, game))
            else:
                key = _picture(db, storage, game, 25)
            row = db.get(Image, key)
            row.is_primary = False
            row.metadata_json = None if slot else {"batch_id": 123}
        with SessionLocal() as db:
            service = ImageService(db, ImageClient(), storage)
            assert service._get_player_image_base64(game, key) == (None, None)


@pytest.mark.parametrize("field,value", [
    ("entity_name", "旁人"), ("entity_key", "npc_旁人"), ("image_type", "item"),
    ("storage_path", "replaced.png"),
])
def test_queued_actor_cannot_reuse_a_reassigned_image_number(slow_models, field, value):
    storage = ImageStorageService()
    with receipts.reader() as (game, _, _):
        with SessionLocal.begin() as db:
            key = _picture(db, storage, game, 25, hero=False)
        with SessionLocal() as db:
            service = RoundIllustrationService(ImageClient(), storage, db)
            old = db.get(Image, key)
            queued = {attr: getattr(old, attr) for attr in (
                "image_id", "image_type", "entity_name", "entity_key", "storage_path", "storage_type",
            )}
            assert service._get_image_url_as_base64(queued, game)
            db.connection().exec_driver_sql(f"UPDATE images SET {field}=? WHERE image_id=?", (value, key))
            assert service._get_image_url_as_base64(queued, game) is None


def _scene_asset(db, storage, game, kind, name, prefix, shade=90):
    data = photo(shade)
    path = f"{game}/{kind}/{prefix}.png"
    storage.get_full_path(path).parent.mkdir(parents=True, exist_ok=True)
    storage.get_full_path(path).write_bytes(data)
    row = Image(
        game_id=game, image_type=kind, entity_key=f"{prefix}_{name}", entity_name=name,
        storage_path=path, storage_type="local", prompt_text="synthetic", is_active=True,
    )
    db.add(row)
    db.flush()
    return {"image_id": row.image_id, "image_type": kind, "entity_name": name, "entity_key": row.entity_key}


@pytest.mark.parametrize("kind,name,prefix", [
    ("item", "木盒", "item"), ("location", "古桥", "landmark"), ("location", "古桥", "location"),
])
@pytest.mark.parametrize("case", ["unknown", "later", "legacy", "published", "known", "absent"])
def test_scene_assets_require_branch_evidence_only_for_collection_cards(slow_models, kind, name, prefix, case):
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        state = session_store.get(game, user).game_loop.get_state()
        database = get_game_db()
        point = database.create_save_point(game, user, state)
        assert point
        with SessionLocal.begin() as db:
            queued = _scene_asset(db, storage, game, kind, name, prefix)
        image_id = queued["image_id"]
        if case in {"legacy", "published"}:
            _legacy_branch(game, image_id, case == "published")
        else:
            if case in {"unknown", "known"}:
                point = database.create_save_point(game, user, state)
                assert point
            if case in {"unknown", "later"}:
                with SessionLocal.begin() as db:
                    db.get(GameState, point).collection_images = None
            assert database.create_save_point(game, user, state)
            confirm(game, user, point)
        with SessionLocal() as db:
            service = RoundIllustrationService(ImageClient(), storage, db)
            permitted = prefix == "location" or case in {"published", "known"}
            refs = scene_references.collect(db, storage, game, f"陆明走到{name}旁。", "陆明")
            assert refs.ids == ([image_id] if permitted else [])
            assert bool(service._get_image_url_as_base64(queued, game)) == permitted


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_models", ["image-01"], indirect=True)
@pytest.mark.parametrize("kind,name,prefix,endpoint", [
    ("item", "木盒", "item", "items"), ("character", "友人", "npc", "characters"),
])
@pytest.mark.parametrize("old_first", [True, False])
async def test_weekly_scene_uses_the_first_authorized_card_after_a_rewind(
    request, slow_models, kind, name, prefix, endpoint, old_first,
):
    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, auth):
        story = "陆明和友人一起打开了木盒。"
        state = session_store.get(game, user).game_loop.get_state()
        state.current_event_data = GameEvent(
            event_description=story, options=OPTIONS, event_id="gift", revision=1, story_date="",
        ).model_dump()
        database = get_game_db()
        point = database.create_save_point(game, user, state)
        assert point
        with SessionLocal.begin() as db:
            old = _scene_asset(db, storage, game, kind, name, prefix)
            db.get(GameState, point).collection_images = None
        assert database.create_save_point(game, user, state)
        restored = confirm(game, user, point)
        async with receipts.asgi(auth) as client:
            client.headers["X-Story-Source-Branch"] = restored.save_branch
            response = await client.post(f"/api/collection/{game}/{endpoint}/{name}/generate-image")
            assert response.status_code == 200
            fresh = response.json()["data"]["image_id"]
        with SessionLocal() as db:
            current = db.get(Image, fresh)
            assert old["image_id"] != fresh and db.get(Image, old["image_id"]).is_active and current.is_active
            new = {field: getattr(current, field) for field in old}
            service = RoundIllustrationService(ImageClient(), storage, db)
            data = storage.get_full_path(current.storage_path).read_bytes()
            sent = request.node.stash[receipts._IMAGE_REQUESTS]
            sent["matches"].clear()
            sent["expected"] = base64.b64encode(service._compress_reference_image(data)).decode("ascii")
            service._generate_round_illustration_sync(
                game_id=game, week=0, round_number=0, stage="event", story_text=story, player_name="陆明",
                character_settings={"relationships": {"key_people": [{"name": "友人"}]}},
                existing_images=[old, new, new] if old_first else [new, old, new],
                established_facts=[
                    {"category": "item", "subject": "木盒", "fact": fact}
                    for fact in ("木盒放在桌上", "收好木盒", "轻叩木盒")
                ],
            )
            assert sent["matches"] == [True]
            assert db.query(SceneImage).filter_by(game_id=game, round_number=0).one().referenced_images == [fresh]


@pytest.mark.parametrize("slow_models", ["image-01"], indirect=True)
@pytest.mark.parametrize("damage", ["missing", "metadata_json"])
def test_weekly_scene_cannot_substitute_an_old_version_for_an_unreadable_current_card(slow_models, damage):
    from src.services.image.collection_keys import visible_card_images
    from src.services.portrait_selection import scene_reference_scope

    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        story = "陆明和友人穿过巷子。"
        state = session_store.get(game, user).game_loop.get_state()
        state.current_event_data = GameEvent(
            event_description=story, options=OPTIONS, event_id="alley", revision=1, story_date="",
        ).model_dump()
        assert get_game_db().create_save_point(game, user, state)
        with SessionLocal.begin() as db:
            old = _picture(db, storage, game, 50, hero=False)
            latest = _picture(db, storage, game, 100, hero=False)
            queued = [
                {"image_id": key, "image_type": "character", "entity_name": "友人", "entity_key": "npc_友人"}
                for key in (old, latest)
            ]
            path = storage.get_full_path(db.get(Image, latest).storage_path)
        _legacy_branch(game, old, True)
        _legacy_branch(game, latest, True)
        if damage == "missing":
            path.unlink()
        else:
            with SessionLocal.begin() as db:
                db.connection().exec_driver_sql("UPDATE images SET metadata_json='{' WHERE image_id=?", (latest,))
        with SessionLocal() as db:
            cards = visible_card_images(
                db, game, player_name="陆明", image_type="character", entity_name="友人",
                scope=scene_reference_scope(db, game),
            )
            assert [row.image_id for _, _, row in cards] == ([latest] if damage == "missing" else [])
            service = RoundIllustrationService(ImageClient(), storage, db)
            service._generate_round_illustration_sync(
                game_id=game, week=0, round_number=0, stage="event", story_text=story, player_name="陆明",
                character_settings={"relationships": {"key_people": [{"name": "友人"}]}}, existing_images=queued,
            )
            assert db.query(SceneImage).filter_by(game_id=game, round_number=0).one().referenced_images == []


@pytest.mark.parametrize("slow_models", ["MiniMax-H3-Image", "image-01"], indirect=True)
def test_unverified_landmark_does_not_hide_an_independent_location_with_the_same_name(request, slow_models):
    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        story = "陆明走过古桥，桥下水声潺潺。"
        state = session_store.get(game, user).game_loop.get_state()
        state.current_event_data = GameEvent(
            event_description=story, options=OPTIONS, event_id="bridge", revision=1, story_date="",
        ).model_dump()
        assert get_game_db().create_save_point(game, user, state)
        with SessionLocal.begin() as db:
            place = _scene_asset(db, storage, game, "location", "古桥", "location", 55)
            landmark = _scene_asset(db, storage, game, "location", "古桥", "landmark")
        _legacy_branch(game, landmark["image_id"], False)
        with SessionLocal() as db:
            service = RoundIllustrationService(ImageClient(), storage, db)
            sent = request.node.stash[receipts._IMAGE_REQUESTS]
            expected = (scene_references.preview(photo(55)) if scene_references.uses_h3(service.image_client)
                        else service._compress_reference_image(photo(55)))
            sent["expected"] = base64.b64encode(expected).decode("ascii")
            service._generate_round_illustration_sync(
                game_id=game, week=0, round_number=0, stage="event", story_text=story,
                player_name="陆明", character_settings={}, existing_images=[landmark, place],
                established_facts=[{"category": "location", "subject": "古桥"}],
            )
            assert sent["matches"] == [True]
            assert db.query(SceneImage).filter_by(game_id=game, round_number=0).one().referenced_images == [
                place["image_id"]
            ]


def test_legacy_unverified_item_is_not_automatically_regenerated(slow_models):
    started, release, _ = slow_models
    release.set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        _timeline(game, user, "legacy", False, storage)
        with SessionLocal() as db:
            service = RoundIllustrationService(ImageClient(), storage, db)
            result = service._generate_entity_image(
                game, "木盒", "item", "旧盒", "宋代", origin=saved_event_origin(db, game)
            )
            assert not started.is_set()
            assert result is None


def _run_session_scene(game):
    from queue import Queue
    from threading import current_thread
    from sqlalchemy import event
    from src.api.services.session_service import session_service

    # Observe the actual background worker on its first database checkout.
    workers = Queue()
    engine = SessionLocal.kw["bind"]

    def observe(*_args):
        workers.put(current_thread())

    event.listen(engine, "checkout", observe)
    try:
        session_service._trigger_illustration_generation(game, 0, 0, "event", STORY, {}, "陆明")
        worker = workers.get(timeout=5)
        worker.join(timeout=10)
        assert not worker.is_alive()
    finally:
        event.remove(engine, "checkout", observe)


@pytest.mark.parametrize("slow_models", ["MiniMax-H3-Image"], indirect=True)
@pytest.mark.parametrize("entry", ["weekly", "session"])
@pytest.mark.parametrize("field", ["clean", "metadata_json", "created_at", "entity_name", "image_type"])
def test_scene_workers_ignore_unrelated_old_gallery_damage(request, slow_models, entry, field):
    from src.api.routers.gameplay.sse_helpers import build_round_illustration_job, _generate_round_illustration

    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        loop = session_store.get(game, user).game_loop
        state = loop.get_state()
        event = GameEvent(event_description=STORY, options=OPTIONS, event_id="window", revision=1, story_date="")
        state.current_event_data = event.model_dump()
        assert get_game_db().create_save_point(game, user, state)
        with SessionLocal.begin() as db:
            key = _picture(db, storage, game, 25, hero=False)
            if field != "clean":
                db.connection().exec_driver_sql(
                    f"UPDATE images SET {field}=CAST(X'FF' AS TEXT) WHERE image_id=?", (key,),
                )
        if entry == "weekly":
            job = build_round_illustration_job(loop, game, event)
            assert job is not None
            _generate_round_illustration(job)
        else:
            _run_session_scene(game)
        with SessionLocal() as db:
            scene = db.query(SceneImage).filter_by(game_id=game).one()
            assert scene.referenced_images == []
        assert request.node.stash[receipts._IMAGE_REQUESTS]["matches"] == [False]


def test_scene_queues_keep_their_active_filter_and_existing_fields(slow_models):
    storage = ImageStorageService()
    with receipts.reader() as (game, _, _):
        with SessionLocal.begin() as db:
            current = _picture(db, storage, game, 20)
            former = _picture(db, storage, game, 40, hero=False)
            db.get(Image, former).is_active = False
            db.connection().exec_driver_sql(
                "UPDATE images SET metadata_json='{', created_at='not-a-date' WHERE image_id=?", (current,)
            )
        with SessionLocal() as db:
            weekly = scene_references.queued_images(db, game, active_only=True)
            assert weekly == [{
                "image_id": current, "image_type": "character", "entity_name": "陆明", "entity_key": "player_main",
            }]
            resumed = scene_references.queued_images(db, game, active_only=False, include_paths=True)
            rows = {item["image_id"]: item for item in resumed}
            assert set(rows) == {current, former}
            assert rows[current] == {
                **weekly[0], "storage_type": "local", "storage_path": f"{game}/character/portrait-20.png",
            }


@pytest.mark.parametrize("kind,name", [("character", "友人"), ("item", "木盒")])
@pytest.mark.parametrize("damage", ["none", "unreadable", "metadata"])
def test_scene_uses_the_recorded_card_when_two_legacy_versions_are_active(
    slow_models, kind, name, damage,
):
    from src.database.collection_snapshot import read_collection_images
    from src.services.image.collection_keys import visible_card_images

    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        older = receipts.seed_image(game, kind, name)
        current = receipts.seed_image(game, kind, name)
        with SessionLocal.begin() as db:
            old = db.get(Image, older)
            old.is_primary = True
            old.version = 9
            chosen = db.get(Image, current)
            assert old.storage_path != chosen.storage_path
            storage.get_full_path(chosen.storage_path).write_bytes(
                b"unreadable" if damage == "unreadable" else photo(145)
            )
            if damage == "metadata":
                db.connection().exec_driver_sql(
                    "UPDATE images SET metadata_json=? WHERE image_id=?", ("{", current),
                )
        state = session_store.get(game, user).game_loop.get_state()
        point = get_game_db().create_save_point(game, user, state)
        assert point
        with SessionLocal() as db:
            cards = list(visible_card_images(
                db, game, player_name="陆明", image_type=kind, entity_name=name,
            ))
            saved = read_collection_images(db.get(GameState, point).collection_images)
            expected = [] if damage == "metadata" else [current]
            assert [row.image_id for _, _, row in cards] == expected
            assert [ref.image_id for ref in saved or ()] == expected
            scene = scene_references.collect(db, storage, game, f"陆明在门口发现了{name}。", "陆明")
            assert scene.ids == ([current] if damage == "none" else [])


@pytest.mark.parametrize("kind,key", [
    ("item", "item_木盒"), ("location", "landmark_古桥"), ("location", "location_1"),
    ("location", "location_古桥"), ("character", "npc_友人"), ("character", None),
])
@pytest.mark.parametrize("signal", ["slot", "batch", "selection", "main"])
def test_mistyped_portrait_cannot_supply_an_object_or_a_place(slow_models, kind, key, signal):
    from src.services.image.collection_keys import visible_card_images
    from tests.test_portrait_rewind_branch import completed_batch

    slow_models[1].set()
    storage = ImageStorageService()
    name = {"item": "木盒", "location": "古桥", "character": "友人"}[kind]
    with receipts.reader() as (game, user, _):
        if signal in {"slot", "selection"}:
            _, _, image_id = completed_batch(storage.local_path, user, game)
        else:
            image_id = receipts.seed_image(game, kind, name)
        with SessionLocal.begin() as db:
            if signal == "slot":
                db.delete(db.get(PortraitSelection, game))
            row = db.get(Image, image_id)
            row.entity_name, row.image_type = name, kind
            row.entity_key = "player_main" if signal == "main" else key
            row.metadata_json = {"batch_id": 1} if signal == "batch" else None
            if signal == "selection":
                from src.database.models import PortraitCandidateSlot

                slot = db.query(PortraitCandidateSlot).filter_by(image_id=image_id).one()
                slot.status = "failed"
        with SessionLocal() as db:
            scene = scene_references.collect(
                db, storage, game, f"陆明在门口看到了{name}。", "陆明", portrait=(None, None),
            )
            assert scene.ids == []
            service = RoundIllustrationService(ImageClient(), storage, db)
            queued = {"image_id": image_id, "entity_key": key, "entity_name": name, "image_type": kind}
            assert service._get_image_url_as_base64(queued, game) is None
            assert all(
                image.image_id != image_id
                for _, _, image in visible_card_images(db, game, player_name="陆明")
            )


@pytest.mark.parametrize("slow_models", ["image-01", "MiniMax-H3-Image"], indirect=True)
@pytest.mark.parametrize("kind,name", [("character", "友人"), ("item", "木盒"), ("location", "古桥")])
@pytest.mark.parametrize("older_active,with_paths", [(True, False), (True, True), (False, True)])
def test_scene_providers_use_the_card_version_even_if_the_queue_starts_with_an_old_image(
    request, slow_models, kind, name, older_active, with_paths,
):
    slow_models[1].set()
    storage = ImageStorageService()
    with receipts.reader() as (game, user, _):
        story = f"陆明转过街角，远远看见了{name}。"
        state = session_store.get(game, user).game_loop.get_state()
        state.current_event_data = GameEvent(
            event_description=story, options=OPTIONS, event_id="card", revision=1, story_date="",
        ).model_dump()
        older, current = (receipts.seed_image(game, kind, name) for _ in range(2))
        with SessionLocal.begin() as db:
            old = db.get(Image, older)
            old.version, old.is_primary, old.is_active = 9, True, older_active
            latest = db.get(Image, current)
            if kind == "location":
                old.entity_key = latest.entity_key = f"landmark_{name}"
            storage.get_full_path(latest.storage_path).write_bytes(photo(145))
        assert get_game_db().create_save_point(game, user, state)
        with SessionLocal() as db:
            queued = scene_references.queued_images(db, game, active_only=not with_paths, include_paths=with_paths)
            queued.sort(key=lambda image: image["image_id"])
            assert [image["image_id"] for image in queued] == [older, current]
            client = ImageClient()
            service = RoundIllustrationService(client, storage, db)
            preview = scene_references.preview if scene_references.uses_h3(client) else service._compress_reference_image
            sent = request.node.stash[receipts._IMAGE_REQUESTS]
            sent["expected"] = base64.b64encode(preview(photo(145))).decode("ascii")
            service._generate_round_illustration_sync(
                game_id=game, week=0, round_number=0, stage="event", story_text=story, player_name="陆明",
                character_settings={"relationships": {"key_people": [{"name": "友人"}]}},
                existing_images=queued,
                established_facts=[
                    {"category": kind, "subject": name, "fact": action + name}
                    for action in ("看到", "走近", "离开")
                ],
            )
            assert db.query(SceneImage).filter_by(game_id=game, round_number=0).one().referenced_images == [current]
            assert sent["matches"] == [True]
