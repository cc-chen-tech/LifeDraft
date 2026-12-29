"""Private local URLs stay readable only while their gallery row is live."""

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from src.database.models import Game, Image, SessionLocal
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
slow_models = receipts.slow_models


@pytest.mark.parametrize(
    "kind", ["character", "location", "landmark", "item", "opening_illustration"]
)
@pytest.mark.parametrize("location", ["relative", "absolute", "migrated"])
async def test_gallery_bytes_follow_current_status_not_file_lifetime(slow_models, kind, location):
    with receipts.reader() as (game, _, auth):
        storage = ImageStorageService()
        identity = receipts.seed_image(game, kind, "桥头")
        with SessionLocal.begin() as db:
            row = db.get(Image, identity)
            key = row.storage_path
            local = storage.get_full_path(key)
            if location == "absolute":
                row.storage_path = str(local)
            if location == "migrated":
                row.storage_path = "/previous/data/images/" + key
        async with receipts.asgi(auth) as client:
            response = await client.get(f"/api/images/{identity}")
            url = response.json()["image_url"]
            first = await client.get(url)
            assert first.status_code == 200 and first.content == local.read_bytes()

            assert (await client.delete(f"/api/images/{identity}")).status_code == 200
            assert local.is_file()  # snapshots and other cards can retain the bytes
            assert (await client.get(f"/api/images/{identity}")).status_code == 404
            assert (await client.get(url)).status_code == 404
            assert first.headers["cache-control"] == "private, no-store"
            assert "expires" not in first.headers


@pytest.mark.parametrize("reference", ["same", "shared_owner", "different", "inactive", "oss", "missing"])
async def test_only_same_games_active_local_reference_authorizes_a_file(slow_models, reference):
    with receipts.reader() as (game, user, auth), receipts.reader() as (other, _, other_auth):
        storage = ImageStorageService()
        identity = receipts.seed_image(game, "item", "木盒")
        with SessionLocal.begin() as db:
            row = db.get(Image, identity)
            key = row.storage_path
            url = storage.get_image_url(key, "local")
            db.delete(row)
            if reference == "shared_owner":
                db.get(Game, other).user_id = user
            if reference != "missing":
                db.add(Image(
                    game_id=other if reference in {"different", "shared_owner"} else game,
                    image_type="item", entity_name="另一件物品", prompt_text="新图",
                    storage_type="oss" if reference == "oss" else "local",
                    storage_path="/previous/data/images/" + key,
                    is_active=reference != "inactive",
                ))
        async with receipts.asgi(auth) as client:
            response = await client.get(url)
            assert response.status_code == (200 if reference in {"same", "shared_owner"} else 404)
            if reference in {"same", "shared_owner"}:
                assert response.content == storage.get_full_path(key).read_bytes()
                assert response.headers["cache-control"] == "private, no-store"
        async with receipts.asgi(other_auth) as client:
            assert (await client.get(url)).status_code == 404


async def test_reader_uses_the_authorized_url_even_for_a_linked_file(slow_models):
    with receipts.reader() as (game, _, auth):
        storage = ImageStorageService()
        identity = receipts.seed_image(game, "item", "木盒")
        with SessionLocal.begin() as db:
            row = db.get(Image, identity)
            original = storage.get_full_path(row.storage_path)
            original_url = storage.get_image_url(row.storage_path, "local")
            linked = f"{game}/item/旧图_%25.png"
            storage.get_full_path(linked).symlink_to(original.resolve())
            row.storage_path = "/old/data/images/" + linked
        async with receipts.asgi(auth) as client:
            url = (await client.get(f"/api/images/{identity}")).json()["image_url"]
            response = await client.get(url)
            assert response.status_code == 200 and response.content == original.read_bytes()
            assert (await client.get(original_url)).status_code == 404
            assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("changed", ["owner", "active", "file", "link"])
async def test_gallery_file_rechecks_visibility_before_returning_bytes(slow_models, changed):
    engine = SessionLocal.kw["bind"]
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    rival = create_engine(engine.url, connect_args={"timeout": 1})
    with receipts.reader() as (game, _, auth), receipts.reader() as (_, other_user, _):
        identity = receipts.seed_image(game, "item", "木盒")
        storage = ImageStorageService()
        with SessionLocal.begin() as db:
            row = db.get(Image, identity)
            path = storage.get_full_path(row.storage_path)
            if changed == "link":
                alias = path.with_name("linked.png")
                alias.symlink_to(path.resolve())
                row.storage_path = str(alias)
            url = storage.get_image_url(row.storage_path, "local")
        changed_during_read = False
        reads = 0

        def retire(conn, cursor, statement, params, context, many):
            nonlocal changed_during_read, reads
            if changed_during_read or not statement.startswith("SELECT images.storage_path"):
                return
            reads += 1
            if changed in {"link", "file"}:
                if reads == 2:
                    new = path.with_name("replacement.png")
                    new.write_bytes(b"other edition")
                    if changed == "link":
                        alias.unlink()
                        alias.symlink_to(new.resolve())
                    else:
                        new.replace(path)
                    changed_during_read = True
                return
            changed_during_read = True
            with Session(rival) as writer, writer.begin():
                if changed == "owner":
                    writer.query(Game).filter_by(game_id=game).update({"user_id": other_user})
                else:
                    writer.query(Image).filter_by(image_id=identity).update({"is_active": False})

        async with receipts.asgi(auth) as client:
            event.listen(engine, "after_cursor_execute", retire)
            try:
                response = await client.get(url)
                assert changed_during_read
                assert response.status_code == 404
            finally:
                event.remove(engine, "after_cursor_execute", retire)
                rival.dispose()


@pytest.mark.parametrize("retained", ["empty", "duplicate", "moved"])
async def test_reader_skips_unavailable_files_after_local_maintenance(slow_models, retained):
    with receipts.reader() as (game, _, auth):
        storage = ImageStorageService()
        identity = receipts.seed_image(game, "item", "木盒")
        with SessionLocal.begin() as db:
            key = db.get(Image, identity).storage_path
            path = storage.get_full_path(key)
            url = storage.get_image_url(key, "local")
        if retained == "empty":
            path.write_bytes(b"")
        elif retained == "duplicate":
            import os

            os.link(path, path.with_name("copy.png"))
        else:
            moved = path.parent.parent / "retired" / path.name
            moved.parent.mkdir()
            path.rename(moved)
            path.symlink_to(moved.resolve())
        async with receipts.asgi(auth) as client:
            response = await client.get(url)
            assert response.status_code == 404
