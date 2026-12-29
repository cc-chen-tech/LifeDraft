"""A collection editor owns its entries, not the last story loaded by this process."""

import asyncio
from copy import deepcopy
from threading import Event
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES

from src.api.services.save_point_preview import open_preview
from src.api.session_store import session_store
from src.database.models import GameState, Image, SessionLocal
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from src.services.image_storage import ImageStorageService
from tests import collection_text_fixture as fixtures

slow_models = fixtures.slow_models

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]
ACTIONS = [
    "items/create",
    "landmarks/create",
    "characters/create",
    "items/木盒",
    "landmarks/古桥",
    "characters/友人",
    "add-entities",
]
BATCH = {
    "items": [{"name": "石砚", "description": "青色"}],
    "landmarks": [{"name": "溪口", "description": "河畔"}],
    "characters": [{"name": "赵芹", "description": "同窗"}],
}
FIELDS = ("items", "characters", "landmarks", "relationships", "collection_exclusions")


async def edit(client, game, action):
    path = f"/api/collection/{game}/{action}"
    if action == "add-entities":
        return await client.post(path, json=BATCH)
    if action.endswith("/create"):
        return await client.post(path, json={"name": "林远"})
    return await client.delete(path)


latest = fixtures.latest


def seed_image(game, entity, name):
    location, storage = ImageStorageService().save_image(_LOCAL_E2E_IMAGE_BYTES, game, entity, name)
    prefix = "npc" if entity == "character" else entity
    with SessionLocal.begin() as db:
        image = Image(
            game_id=game,
            image_type=entity,
            entity_key=f"{prefix}_{name}",
            entity_name=name,
            prompt_text="source",
            storage_path=location,
            storage_type=storage,
            is_active=True,
        )
        db.add(image)
        db.flush()
        return image.image_id


@pytest.mark.parametrize("action", ACTIONS)
async def test_manual_edit_preserves_another_connection_and_only_changes_its_entry(
    slow_models, action
):
    with fixtures.reader() as (game, user, headers):
        async with fixtures.asgi(headers) as client:
            before = latest(game)
            before["round_history"].append({"event_description": "次日，城门大开。"})
            before["items"]["手炉"] = {"name": "手炉", "description": "旅店所得"}
            before["collection_exclusions"] = {"items": ["旧书"]}
            fixtures.save(game, before)
            response = await edit(client, game, action)
            assert response.status_code == 200 and response.json()["success"]
            saved = latest(game)
            assert saved["round_history"] == before["round_history"]
            assert saved["items"]["手炉"] == before["items"]["手炉"]
            assert "旧书" in saved["collection_exclusions"]["items"]
            active = session_store.get(game, user).game_loop.get_state()
            if action == "add-entities":
                for field, records in BATCH.items():
                    name = records[0]["name"]
                    assert saved[field][name] == getattr(active, field)[name]
                assert saved["relationships"]["赵芹"] == active.relationships["赵芹"]
            else:
                field, target = action.split("/")
                if target == "create":
                    assert response.json()[field[:-1]]["name"] == "林远"
                    assert saved[field]["林远"] == getattr(active, field)["林远"]
                    if field == "characters":
                        assert (
                            response.json()["character"]["affinity"]
                            == saved["relationships"]["林远"]
                            == 50
                        )
                    elif field == "landmarks":
                        assert response.json()["landmark"]["appear_count"] == 1
                else:
                    assert target not in saved[field]
                    assert target not in getattr(active, field)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    "trigger",
    [
        "CREATE TRIGGER reject_save BEFORE INSERT ON game_states BEGIN SELECT RAISE(ABORT,'busy'); END",
        "CREATE TRIGGER reject_save AFTER INSERT ON game_states BEGIN SELECT RAISE(ABORT,'busy'); END",
    ],
    ids=["before-insert", "after-insert"],
)
async def test_rejected_snapshot_does_not_mutate_live_entries_or_remove_their_images(
    slow_models, action, trigger
):
    with fixtures.reader() as (game, user, headers):
        async with fixtures.asgi(headers) as client:
            original = session_store.get(game, user).game_loop.get_state()
            original.relationships["友人"] = 73
            assert get_game_db().save_game_progress(game, original)
            committed = latest(game)
            before = {field: deepcopy(getattr(original, field)) for field in FIELDS}
            field = action.split("/")[0]
            entity, key = {
                "characters": ("character", "友人"),
                "landmarks": ("landmark", "古桥"),
            }.get(field, ("item", "木盒"))
            photo = seed_image(game, entity, key)
            with SessionLocal.begin() as db:
                db.execute(text(trigger))
            response = await edit(client, game, action)
            assert response.status_code == 500 and "保存" in response.json()["detail"]
            assert latest(game) == committed
            assert before == {field: getattr(original, field) for field in FIELDS}
            with SessionLocal.begin() as db:
                image = db.get(Image, photo)
                assert ImageStorageService().get_image_data(image.storage_path, image.storage_type)
                db.execute(text("DROP TRIGGER reject_save"))
            assert (await edit(client, game, action)).status_code == 200


@pytest.mark.parametrize(
    "action", ["items/木盒", "landmarks/古桥", "characters/友人", "add-entities"]
)
async def test_manual_edits_reject_changed_entries_without_partial_batch_or_deleting_media(
    slow_models, action
):
    with fixtures.reader() as (game, user, headers):
        async with fixtures.asgi(headers) as client:
            field, name = action.split("/") if action != "add-entities" else ("items", "石砚")
            image_id = seed_image(game, field[:-1], name)
            database = get_game_db()
            state = PlayerState.from_dict(database.load_saved_game(game, user))
            getattr(state, field)[name] = {"name": name, "description": "新记录"}
            assert database.save_game_progress(game, state)
            before = latest(game)
            assert (await edit(client, game, action)).status_code == 409
            assert latest(game) == before
            with SessionLocal() as db:
                image = db.get(Image, image_id)
                assert ImageStorageService().get_image_data(image.storage_path, image.storage_type)


async def test_pending_creation_cannot_be_claimed_by_a_batch(slow_models):
    started, release, expired = slow_models
    with fixtures.reader() as (game, _, headers):
        async with fixtures.asgi(headers) as client:
            pending = asyncio.create_task(
                client.post(
                    f"/api/collection/{game}/items/create",
                    json={"name": "纸鸢", "generate_description": True},
                )
            )
            try:
                assert await asyncio.to_thread(started.wait, 5)
                body = {**BATCH, "items": [{"name": "纸鸢", "description": "旧稿"}]}
                duplicate = await client.post(f"/api/collection/{game}/add-entities", json=body)
            finally:
                release.set()
                result = await pending
            assert (duplicate.status_code, result.status_code, expired.is_set()) == (
                409,
                200,
                False,
            )
            saved = latest(game)
            assert "溪口" not in saved["landmarks"] and "赵芹" not in saved["characters"]


async def test_unconfirmed_preview_is_read_only(slow_models):
    with fixtures.reader() as (game, user, headers):
        player = session_store.get(game, user).game_loop.get_state()
        point = get_game_db().create_save_point(game, user, player, "备份")
        preview = open_preview(point, user)
        try:
            before = latest(game)
            async with fixtures.asgi(headers) as client:
                for action in ACTIONS:
                    assert (await edit(client, game, action)).status_code == 409
            assert latest(game) == before
        finally:
            preview.game_loop.shutdown()
            preview.game_loop.ai_generator.ai_client.client.close()


async def test_retirement_between_flush_and_commit_prevents_publication(slow_models):
    with fixtures.reader() as (game, user, headers):
        player = session_store.get(game, user).game_loop.get_state()
        before = latest(game)
        engine = SessionLocal.kw["bind"]
        paused, resume = Event(), Event()

        def pause(conn, cursor, statement, params, context, many):
            if statement.lstrip().startswith("INSERT INTO game_states"):
                paused.set()
                assert resume.wait(5)

        async with fixtures.asgi(headers) as client:
            event.listen(engine, "after_cursor_execute", pause)
            pending = asyncio.create_task(edit(client, game, "add-entities"))
            try:
                assert await asyncio.to_thread(paused.wait, 5)
                assert session_store.remove(game, user)
                assert (await client.get("/api/health")).status_code == 200
            finally:
                resume.set()
                response = await pending
                event.remove(engine, "after_cursor_execute", pause)
        assert session_store.get(game, user) is None
        assert response.status_code == 409
        assert latest(game) == before
        assert "石砚" not in player.items and "赵芹" not in player.relationships


async def test_parallel_manual_creates_keep_their_siblings_and_reject_duplicates(slow_models):
    with fixtures.reader() as (game, user, headers):
        async with fixtures.asgi(headers) as client:
            url = f"/api/collection/{game}/characters/create"
            results = await asyncio.gather(
                *(client.post(url, json={"name": name}) for name in ["林远", "林远", "赵芹"])
            )
        assert sorted(r.status_code for r in results) in ([200, 200, 400], [200, 200, 409])
        saved = latest(game)
        player = session_store.get(game, user).game_loop.get_state()
        assert saved["relationships"] == player.relationships == {"林远": 50, "赵芹": 50}
        assert saved["characters"] == player.characters


async def test_old_branch_cannot_change_identical_entries(slow_models):
    with fixtures.reader() as (game, user, headers):
        newer = {**latest(game), "save_branch": "after-confirm"}
        with SessionLocal.begin() as db:
            db.add(GameState(game_id=game, week=newer["week"], age=newer["age"], state_json=newer))
        async with fixtures.asgi(headers) as client:
            for action in ACTIONS:
                assert (await edit(client, game, action)).status_code == 409
        assert latest(game) == newer


async def test_delete_uses_the_exact_legacy_key(slow_models):
    with fixtures.reader() as (game, user, headers):
        player = session_store.get(game, user).game_loop.get_state()
        player.items[" 木盒 "] = {"name": " 木盒 ", "description": "旧档"}
        assert get_game_db().save_game_progress(game, player)
        async with fixtures.asgi(headers) as client:
            response = await edit(client, game, "items/%20木盒%20")
        assert response.status_code == 200
        assert (
            latest(game)["items"]
            == player.items
            == {"木盒": {"name": "木盒", "description": "木盒"}}
        )


async def test_new_entries_cannot_be_backdated_by_an_old_session(slow_models):
    with fixtures.reader() as (game, user, headers):
        database = get_game_db()
        newer = PlayerState.from_dict(database.load_saved_game(game, user))
        newer.week += 1
        assert database.save_game_progress(game, newer)
        before = latest(game)
        async with fixtures.asgi(headers) as client:
            for action in ["items/create", "landmarks/create", "add-entities"]:
                assert (await edit(client, game, action)).status_code == 409
        assert latest(game) == before


async def test_recreated_item_keeps_its_picture_if_another_writer_replaces_it_after_commit(
    slow_models,
):
    with fixtures.reader() as (game, user, headers):
        image_id = seed_image(game, "item", "木盒")
        restored = Event()

        other = create_engine(SessionLocal.kw["bind"].url)

        def replace_after_save(session):
            with Session(other) as writer:
                row = (
                    writer.query(GameState)
                    .filter_by(game_id=game)
                    .order_by(GameState.state_id.desc())
                    .first()
                )
                if restored.is_set() or "木盒" in row.state_json["items"]:
                    return
                restored.set()
                newer = PlayerState.from_dict(row.state_json)
                newer.items["木盒"] = {"name": "木盒", "description": "后来所得"}
                newer.collection_exclusions.pop("items", None)
                writer.add(
                    GameState(
                        game_id=game, week=newer.week, age=newer.age, state_json=newer.to_dict()
                    )
                )
                writer.commit()

        async with fixtures.asgi(headers) as client:
            event.listen(SessionLocal, "after_commit", replace_after_save)
            try:
                response = await edit(client, game, "items/木盒")
            finally:
                event.remove(SessionLocal, "after_commit", replace_after_save)
                other.dispose()
        assert restored.is_set() and response.status_code == 200
        assert latest(game)["items"]["木盒"]["description"] == "后来所得"
        with SessionLocal() as db:
            image = db.get(Image, image_id)
            assert ImageStorageService().get_image_data(image.storage_path, image.storage_type)


@pytest.mark.parametrize("field", ["items", "landmarks", "characters"])
async def test_delete_exact_batch_key_and_only_its_own_image(slow_models, field):
    name, other = "林%20远", "林 远"
    with fixtures.reader() as (game, user, auth):
        async with fixtures.asgi(auth) as client:
            body = {field: [{"name": key, "description": "原记"} for key in (name, other)]}
            base = f"/api/collection/{game}"
            assert (await client.post(base + "/add-entities", json=body)).status_code == 200
            assert {name, other} <= latest(game)[field].keys()
            removed, kept = (seed_image(game, field[:-1], key) for key in (name, other))
            url = f"{base}/{field}/{quote(name,safe='')}"
            assert (await client.delete(url)).status_code == 200
            assert (await client.delete(url)).status_code == 404
            saved = latest(game)
            live = session_store.get(game, user).game_loop.get_state()
            for key in ([field, "relationships"] if field == "characters" else [field]):
                assert other in saved[key] and name not in saved[key]
                assert getattr(live, key) == saved[key]
            with SessionLocal() as db:
                assert db.get(Image, removed) is None
                image = db.get(Image, kept)
                assert ImageStorageService().get_image_data(image.storage_path, image.storage_type)


@pytest.mark.parametrize("action", ["characters/create", "characters/友人", "add-entities"])
@pytest.mark.parametrize("old_cast", [False, True])
async def test_cold_collection_accepts_legacy_profiles_without_rewriting_them(
    slow_models, action, old_cast
):
    with fixtures.reader() as (game, user, auth):
        before = latest(game)
        for key in ("character_settings", "player_name", "age", "week"):
            before.pop(key, None)
        if old_cast:
            before["character_settings"] = {"relationships": [{"name": "家人"}]}
        fixtures.save(game, before)
        assert session_store.remove(game, user)
        async with fixtures.asgi(auth) as client:
            response = await edit(client, game, action)
        assert response.status_code == 200
        saved = latest(game)
        assert saved.get("character_settings") == before.get("character_settings")
        if action == "characters/友人":
            assert "友人" not in saved["characters"]
        else:
            name = "林远" if action == "characters/create" else "赵芹"
            assert name in saved["characters"] and name in saved["relationships"]


async def test_delayed_batch_cannot_restore_a_newer_auto_recognition_exclusion(slow_models):
    with fixtures.reader() as (game, user, auth):
        saved = {**latest(game), "collection_exclusions": {"items": ["石砚"]}}
        fixtures.save(game, saved)
        async with fixtures.asgi(auth) as client:
            response = await client.post(
                f"/api/collection/{game}/add-entities", json={**BATCH, "automatic": True}
            )
        assert response.status_code == 409
        assert latest(game) == saved
        assert "石砚" not in session_store.get(game, user).game_loop.get_state().items


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("cold", [False, True])
async def test_confirmed_rewind_only_accepts_edits_from_the_current_branch(
    slow_models, action, cold
):
    from src.api.services.save_point_preview import confirm_preview

    with fixtures.reader() as (game, user, auth):
        db = get_game_db()
        player = session_store.get(game, user).game_loop.get_state()
        point = db.create_save_point(game, user, player, "回档前")
        preview = open_preview(point, user)
        assert confirm_preview(db, game, user, preview.preview.etag)
        before = latest(game)
        if cold:
            assert session_store.remove(game, user)
            preview.game_loop.shutdown()
            preview.game_loop.ai_generator.ai_client.client.close()

        async with fixtures.asgi(auth) as client:
            rejected = await edit(client, game, action)
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["code"] == "stale_collection_source"
        assert latest(game) == before
        if cold:
            assert session_store.get(game, user) is None
        headers = {**auth, "X-Story-Source-Branch": before["save_branch"]}
        async with fixtures.asgi(headers) as client:
            assert (await edit(client, game, action)).status_code == 200
        assert latest(game)["save_branch"] == before["save_branch"]


async def test_wrong_request_branch_cannot_edit_any_collection_entry(slow_models):
    with fixtures.reader() as (game, user, auth):
        before = latest(game)
        async with fixtures.asgi({**auth, "X-Story-Source-Branch": "b" * 32}) as client:
            for action in ACTIONS:
                assert (await edit(client, game, action)).status_code == 409
        assert latest(game) == before


async def test_newly_protected_person_cannot_be_deleted_by_a_stale_editor(slow_models):
    with fixtures.reader() as (game, user, auth):
        before = latest(game)
        before["character_settings"] = {"relationships": {"key_people": [{"name": "友人"}]}}
        fixtures.save(game, before)
        async with fixtures.asgi(auth) as client:
            assert (await edit(client, game, "characters/友人")).status_code == 409
        assert latest(game) == before
