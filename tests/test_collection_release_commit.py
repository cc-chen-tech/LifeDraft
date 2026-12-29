"""A retired file may gain a new owner even after the last database read."""


import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from src.database.models import Image, SceneImage, SessionLocal
from src.database.singletons import get_game_db
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts
from tests.test_collection_snapshot_batch import stage

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("claim", [
    "same", "peer", "scene", "migrated_link", "replace", "overwrite", "copy",
])
def test_publish_between_owner_read_and_unlink(slow_models, claim):
    with receipts.reader() as (game, user, _), receipts.reader() as (peer, _, _):
        point, ids, paths = stage(game, 1)
        old = paths[0]
        payload = old.read_bytes()
        storage = ImageStorageService()
        with SessionLocal() as db:
            key = db.get(Image, ids[0]).storage_path

        engine = SessionLocal.kw["bind"]
        writer = create_engine(engine.url, connect_args={"timeout": 1})
        deleting = committed = scanned = finished = False
        claimed = []

        def watch(conn, cursor, statement, params, context, many):
            nonlocal deleting, scanned
            if "DELETE FROM images" in statement:
                deleting = True
            if committed and "scene_images.storage_path" in statement:
                scanned = True

        def mark(conn):
            nonlocal committed
            committed = deleting

        def publish(session, transaction):
            nonlocal finished
            if not scanned or finished or transaction.parent is not None or session.get_bind() is not engine:
                return
            finished = True
            assert old.read_bytes() == payload
            if claim == "replace":
                replacement = old.with_suffix(".new")
                replacement.write_bytes(b"replacement")
                replacement.replace(old)
            elif claim == "overwrite":
                old.write_bytes(b"replacement")
            else:
                path = key
                if claim in ("copy", "migrated_link"):
                    path = f"{peer}/archive/other.png"
                    alias = storage.get_full_path(path)
                    alias.parent.mkdir(parents=True)
                    if claim == "copy":
                        alias.write_bytes(payload)
                    else:
                        alias.symlink_to(old)
                        path = "/old/data/images/" + path
                with Session(writer) as other, other.begin():
                    assert other.get(Image, ids[0]) is None
                    if claim == "scene":
                        other.add(SceneImage(
                            game_id=peer, round_number=0, scene_description="旧桥",
                            final_prompt="桥", storage_path=path,
                        ))
                    else:
                        other.add(Image(
                            game_id=game if claim == "same" else peer, image_type="item",
                            entity_name="溪石", prompt_text="石", storage_path=path,
                        ))
                claimed.append(path)

        event.listen(engine, "before_cursor_execute", watch)
        event.listen(engine, "commit", mark)
        event.listen(Session, "after_transaction_end", publish)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", watch)
            event.remove(engine, "commit", mark)
            event.remove(Session, "after_transaction_end", publish)
            writer.dispose()

        assert finished
        if claim in ("replace", "overwrite"):
            assert old.read_bytes() == b"replacement"
        else:
            assert len(claimed) == 1
            with SessionLocal() as db:
                row = db.query(SceneImage if claim == "scene" else Image).filter_by(storage_path=claimed[0]).one()
                assert row.game_id == (game if claim == "same" else peer)
            assert storage.get_full_path(storage._local_url_path(claimed[0])).read_bytes() == payload
            assert old.exists() == (claim != "copy")


@pytest.mark.parametrize("moment", ["commit", "held", "replacement"])
def test_final_rename_fences_database_writers_and_unlinks_only_the_old_name(slow_models, moment):
    with receipts.reader() as (game, user, _):
        point, ids, paths = stage(game, 1)
        old = paths[0]
        payload = old.read_bytes()
        with SessionLocal() as db:
            key = db.get(Image, ids[0]).storage_path
            timeout = db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one()

        engine = SessionLocal.kw["bind"]
        writer = create_engine(engine.url, connect_args={"timeout": 1})
        late = Session(writer)
        observed = []

        def publish(conn, cursor, statement, params, context, many):
            if statement != "BEGIN IMMEDIATE" or observed:
                return
            observed.append(cursor.connection.execute("PRAGMA busy_timeout").fetchone()[0])
            if moment == "replacement":
                return
            assert old.read_bytes() == payload
            late.add(Image(
                game_id=game, image_type="item", entity_name="新图",
                prompt_text="新图", storage_path=key,
            ))
            late.flush()
            if moment == "commit":
                late.commit()

        def replace(session, transaction):
            if moment == "replacement" and observed and transaction.parent is None and not old.exists():
                old.write_bytes(b"later file")

        event.listen(engine, "before_cursor_execute", publish)
        event.listen(Session, "after_transaction_end", replace)
        try:
            assert get_game_db().delete_save_point(point, user)
            if moment == "held":
                late.commit()
        finally:
            event.remove(Session, "after_transaction_end", replace)
            event.remove(engine, "before_cursor_execute", publish)
            late.close()
            writer.dispose()
        assert observed == [0]
        with SessionLocal() as db:
            assert db.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == timeout
            if moment != "replacement":
                assert db.query(Image).filter_by(storage_path=key).one().entity_name == "新图"
        assert old.read_bytes() == (b"later file" if moment == "replacement" else payload)
        assert not list(old.parent.glob(".retired-*"))
