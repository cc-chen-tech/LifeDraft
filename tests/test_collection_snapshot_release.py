"""Reclaim only deferred collection removals after the last snapshot is gone."""

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES
from src.api.session_store import session_store
from src.database.models import CollectionImageJob, GameState, Image, SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.database.state_repository import StateRepository
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts

slow_models = receipts.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def snapshot(game, user, *, manual=True):
    state = session_store.get(game, user).game_loop.get_state()
    db = get_game_db()
    if manual:
        point = db.create_save_point(game, user, state)
        assert point
        return point
    assert db.save_game_progress(game, state)


def stored(image_id):
    with SessionLocal() as db:
        image = db.get(Image, image_id)
        return ImageStorageService().get_full_path(image.storage_path) if image else None


@pytest.mark.parametrize("kind,name", [("item", "木盒"), ("character", "友人"), ("landmark", "古桥")])
@pytest.mark.parametrize("manual", [True, False])
async def test_only_last_snapshot_releases_deleted_collection_file(slow_models, kind, name, manual):
    with receipts.reader() as (game, user, auth):
        old = receipts.seed_image(game, kind, name)
        original = stored(old)
        point = snapshot(game, user)
        last = snapshot(game, user, manual=manual)
        async with receipts.asgi(auth) as client:
            assert (await client.delete(f"/api/collection/{game}/{kind}s/{name}")).status_code == 200
        assert get_game_db().delete_save_point(point, user)
        assert stored(old) == original and original.exists()
        if manual:
            assert get_game_db().delete_save_point(last, user)
        else:
            repo = StateRepository()
            repo.AUTO_SNAPSHOT_KEEP_COUNT = 1
            with SessionLocal() as db:
                assert repo._prune_old_auto_snapshots(db, game) > 0
        assert not original.exists() and stored(old) is None


@pytest.mark.parametrize("kind,name", [("item", "木盒"), ("character", "友人")])
async def test_last_snapshot_releases_redraw_but_not_new_image(slow_models, kind, name):
    slow_models[1].set()
    with receipts.reader() as (game, user, auth):
        old = receipts.seed_image(game, kind, name)
        original = stored(old)
        point = snapshot(game, user)
        async with receipts.asgi(auth) as client:
            response = await client.post(
                f"/api/collection/{game}/{kind}s/{name}/regenerate-image", json={"feedback": "清晨"}
            )
            assert response.status_code == 200
            new = response.json()["data"]["image_id"]
        assert stored(old) == original and original.exists()
        assert get_game_db().delete_save_point(point, user)
        assert not original.exists() and stored(old) is None
        assert stored(new).exists()


@pytest.mark.parametrize(
    "case", ["gallery", "active", "changed", "other_save", "queued", "running", "child", "scene", "abort"]
)
async def test_ambiguous_or_busy_image_is_kept(slow_models, case):
    with receipts.reader() as (game, user, auth), receipts.reader() as (other, _, _):
        old = receipts.seed_image(game, "item", "木盒")
        point = snapshot(game, user)
        async with receipts.asgi(auth) as client:
            endpoint = f"/api/images/{old}" if case == "gallery" else f"/api/collection/{game}/items/木盒"
            assert (await client.delete(endpoint)).status_code == 200
        with SessionLocal.begin() as db:
            row = db.get(Image, old)
            if case == "active":
                row.is_active = True
            elif case == "changed":
                row.storage_path, _ = ImageStorageService().save_image(
                    _LOCAL_E2E_IMAGE_BYTES, game, "item", "另一版"
                )
            elif case in ("queued", "running"):
                db.add(CollectionImageJob(
                    job_id="later", game_id=game, user_id=user, entity_type="item", name="木盒",
                    active_key="new", request_digest="new", status=case, redraw=True,
                ))
            elif case in ("other_save", "child"):
                db.add(Image(
                    game_id=other if case == "other_save" else game,
                    entity_name="同图", image_type="item", prompt_text="同图",
                    primary_image_id=old if case == "child" else None,
                    storage_path="child.png" if case == "child" else "/old/data/images/" + row.storage_path,
                ))
            elif case == "scene":
                db.add(SceneImage(
                    game_id=game, round_number=0, storage_path="bridge.png", referenced_images=[old],
                    scene_description="桥", final_prompt="桥",
                ))
            elif case == "abort":
                db.execute(text(
                    "CREATE TRIGGER fail_release BEFORE DELETE ON images "
                    "BEGIN SELECT RAISE(ABORT, 'defer'); END"
                ))
        file = stored(old)
        assert get_game_db().delete_save_point(point, user)
        assert stored(old) == file and file.exists()
        with SessionLocal() as db:
            assert db.get(GameState, point) is None
        if case in ("running", "queued", "abort"):
            with SessionLocal.begin() as db:
                if case == "abort":
                    db.execute(text("DROP TRIGGER fail_release"))
                else:
                    job = db.get(CollectionImageJob, "later")
                    job.status, job.active_key = "cancelled", None
            assert get_game_db().delete_save_point(snapshot(game, user), user)
            assert not file.exists() and stored(old) is None


async def test_another_snapshot_committed_before_cleanup_takes_the_game_lock(slow_models):
    with receipts.reader() as (game, user, auth):
        old = receipts.seed_image(game, "item", "木盒")
        original = stored(old)
        point = snapshot(game, user)
        with SessionLocal() as db:
            saved = db.get(GameState, point)
            refs, story = saved.collection_images, saved.state_json
        async with receipts.asgi(auth) as client:
            assert (await client.delete(f"/api/collection/{game}/items/木盒")).status_code == 200

        engine = SessionLocal.kw["bind"]
        other = create_engine(engine.url, connect_args={"timeout": 1})
        newest = None

        def retain(conn, cursor, statement, params, ctx, many):
            nonlocal newest
            if newest or "UPDATE games SET updated_at = updated_at" not in statement:
                return
            with Session(other) as writer, writer.begin():
                assert writer.get(GameState, point) is None
                replacement = GameState(
                    game_id=game, week=0, age=27, state_json=story,
                    is_save_point=True, collection_images=refs,
                )
                writer.add(replacement)
                writer.flush()
                newest = replacement.state_id

        event.listen(engine, "before_cursor_execute", retain)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", retain)
            other.dispose()
        assert newest and stored(old) == original and original.exists()
        assert get_game_db().delete_save_point(newest, user)
        assert stored(old) is None and not original.exists()


@pytest.mark.parametrize("field, damaged", [
    ("metadata_json", "{"), ("created_at", "2027-02-29 08:00:00"),
    ("storage_path", b"\xff"), ("entity_key", b"\xff"),
])
async def test_corrupt_old_card_cannot_block_removal_or_lose_the_saved_peer(slow_models, field, damaged):
    with receipts.reader() as (game, user, auth):
        good = receipts.seed_image(game, "item", "木盒")
        original = stored(good)
        point = snapshot(game, user)
        damaged_id = receipts.seed_image(game, "item", "木盒")
        damaged_file = stored(damaged_id)
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql(
                f"UPDATE images SET {field}=CAST(? AS TEXT) WHERE image_id=?", (damaged, damaged_id)
            )
        async with receipts.asgi(auth) as client:
            result = await client.delete(f"/api/collection/{game}/items/木盒")
            assert result.status_code == 200
        with SessionLocal() as db:
            assert not db.query(Image.image_id).filter_by(game_id=game, is_active=True).count()
            last = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
            assert "木盒" not in last.state_json["items"]
        assert original.exists() and damaged_file.exists()
        assert get_game_db().delete_save_point(point, user)
        assert damaged_file.exists()
