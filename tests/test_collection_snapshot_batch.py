"""Bound cleanup work without losing protection at a commit or batch boundary."""

import os

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from src.database.collection_snapshot import new_game_state
from src.database.models import (
    CollectionImageJob, GameState, Image, PortraitCandidateBatch, PortraitCandidateSlot, PortraitImageGenerationJob,
    PortraitSelection, SceneImage, SessionLocal,
)
from src.database.singletons import get_game_db
from src.database.state_repository import StateRepository
from src.services.image.collection_retirement import retire_collection_images
from src.services.image.ownership import StoredImage
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration


def save_ref(db, asset, kind, name):
    current = db.query(GameState).filter_by(game_id=asset.game_id).order_by(GameState.state_id.desc()).first()
    db.add(GameState(
        game_id=asset.game_id, age=current.age, week=current.week, state_json=current.state_json,
        is_save_point=True, collection_images={"version": 1, "images": [{
            "kind": kind, "name": name, "image_id": asset.image_id,
            "fingerprint": asset.fingerprint(),
        }]},
    ))
    db.flush()


def stage(game, count):
    names = [f"木盒_{n}%" for n in range(count)]
    ids = [receipts.seed_image(game, "item", name) for name in names]
    with SessionLocal.begin() as db:
        rows = db.query(Image).filter(Image.image_id.in_(ids)).order_by(Image.image_id).all()
        point = new_game_state(
            db, game_id=game, week=0, age=27, is_save_point=True,
            state_json={"items": dict.fromkeys(names, {})},
        )
        db.add(point)
        db.flush()
        assert not retire_collection_images(db, game, rows)
        storage = ImageStorageService()
        return point.state_id, ids, [storage.get_full_path(r.storage_path) for r in rows]


@pytest.mark.parametrize("count", [1, 20, 60])
def test_cleanup_rechecks_references_at_lock_and_after_commit(slow_models, count):
    with receipts.reader() as (game, user, _):
        point, ids, paths = stage(game, count)
        engine = SessionLocal.kw["bind"]
        queries = []

        def record(conn, cursor, statement, params, context, many):
            queries.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        with SessionLocal() as db:
            assert not db.query(Image).filter(Image.image_id.in_(ids)).count()
        assert not any(p.exists() for p in paths)
        # Dry run before global path resolution, authoritative checks under
        # the game lock and after commit, then a fresh path read per file.
        refs = [i for i, sql in enumerate(queries) if "game_states.collection_images" in sql]
        paths_read = [i for i, sql in enumerate(queries) if "scene_images.storage_path" in sql]
        lock = next(i for i, sql in enumerate(queries) if "UPDATE games SET updated_at = updated_at" in sql)
        delete = next(i for i, sql in enumerate(queries) if "DELETE FROM images" in sql)
        assert len(refs) == 3 and len(paths_read) == count + 2
        assert refs[0] < paths_read[0] < lock < refs[1] < paths_read[1] < delete < refs[2] < paths_read[2]
        assert all("images.prompt_text" not in sql for sql in queries)
        assert sum(sql.lstrip().upper().startswith("SELECT") for sql in queries) <= 24 + count


def test_mixed_batch_keeps_only_protected_rows_and_their_files(slow_models):
    with receipts.reader() as (game, user, _), receipts.reader() as (other, _, _):
        point, ids, paths = stage(game, 73)
        with SessionLocal.begin() as db:
            first = db.get(Image, ids[0])
            save_ref(db, StoredImage.capture(first), "item", first.entity_name)
            db.add(Image(
                game_id=other, image_type="item", entity_name="别名", prompt_text="x",
                storage_path="/old/data/images/" + db.get(Image, ids[1]).storage_path,
            ))
            db.add(Image(
                game_id=game, image_type="item", entity_name="衍生", prompt_text="x",
                primary_image_id=ids[2], storage_path="child.png",
            ))
            db.add(SceneImage(
                game_id=game, round_number=0, scene_description="桥", final_prompt="x",
                storage_path=db.get(Image, ids[-1]).storage_path, referenced_images=[str(ids[3])],
            ))
            db.add(PortraitSelection(game_id=game, image_id=ids[4]))
            job = PortraitImageGenerationJob(
                game_id=game, user_id=user, request_json={}, image_id=ids[5], status="succeeded",
            )
            db.add(job)
            db.flush()
            batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="generate")
            db.add(batch)
            db.flush()
            db.add(PortraitCandidateSlot(
                batch_id=batch.batch_id, slot_index=0, image_id=ids[-2], status="ready",
            ))
        assert get_game_db().delete_save_point(point, user)
        protected = set(ids[:6] + ids[-2:])
        with SessionLocal() as db:
            assert {r.image_id for r in db.query(Image).filter(Image.image_id.in_(ids))} == protected
        assert {key for key, path in zip(ids, paths) if path.exists()} == protected


@pytest.mark.parametrize("link", ["symlink", "migrated", "hardlink", "copy"])
def test_different_names_can_still_reference_the_same_file(slow_models, link):
    with receipts.reader() as (game, user, _), receipts.reader() as (other, _, _):
        point, ids, paths = stage(game, 2)
        storage = ImageStorageService()
        original, separate = paths
        original_bytes = original.read_bytes()
        key = f"{other}/archived/alias.png"
        alias = storage.get_full_path(key)
        alias.parent.mkdir(parents=True)
        if link == "copy":
            alias.write_bytes(original_bytes)
        elif link == "hardlink":
            os.link(original, alias)
        else:
            alias.symlink_to(original)
        with SessionLocal.begin() as db:
            if link == "migrated":
                db.add(SceneImage(
                    game_id=other, round_number=1, scene_description="旧图", final_prompt="x",
                    storage_path="/old/data/images/" + key,
                ))
            else:
                db.add(Image(
                    game_id=other, image_type="item", entity_name="别名", prompt_text="x",
                    storage_path=key, is_active=False,
                ))

        assert get_game_db().delete_save_point(point, user)
        assert alias.read_bytes() == original_bytes
        assert original.exists() == (link != "copy")
        assert not separate.exists()
        with SessionLocal() as db:
            assert (db.get(Image, ids[0]) is not None) == (link != "copy")
            assert db.get(Image, ids[1]) is None


@pytest.mark.parametrize("bad", ["old_file", "old_loop", "old_nul", "current_file"])
def test_invalid_path_does_not_hide_a_valid_alias_or_block_unrelated_cleanup(
    slow_models, tmp_path_factory, bad,
):
    with receipts.reader() as (game, user, _), receipts.reader() as (other, _, _):
        point, ids, paths = stage(game, 2)
        key = f"{other}/alias.png"
        current = ImageStorageService().get_full_path(key)
        root = tmp_path_factory.mktemp("archive") / "data"
        old = root / "images" / key
        alias = old if bad == "current_file" else current
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(paths[0])
        reference = str(old)
        if bad == "current_file":
            current.parent.write_bytes(b"not a directory")
        elif bad == "old_nul":
            reference = f"/archive\0legacy/data/images/{key}"
        elif bad == "old_loop":
            root.symlink_to(root)
        else:
            root.write_bytes(b"not a directory")
        with SessionLocal.begin() as db:
            db.add(SceneImage(
                game_id=other, round_number=0, scene_description="旧图", final_prompt="x",
                storage_path=reference,
            ))
        assert get_game_db().delete_save_point(point, user)
        assert alias.samefile(paths[0]) and not paths[1].exists()
        with SessionLocal() as db:
            assert db.get(Image, ids[0]) is not None and db.get(Image, ids[1]) is None


def test_new_scene_owner_of_a_previously_unrelated_path_before_lock(slow_models):
    with receipts.reader() as (game, user, _), receipts.reader() as (other, _, _):
        point, ids, paths = stage(game, 1)
        key = f"{other}/existing.png"
        alias = ImageStorageService().get_full_path(key)
        alias.parent.mkdir(exist_ok=True)
        alias.write_bytes(b"unrelated")
        with SessionLocal.begin() as db:
            db.add(Image(
                game_id=other, image_type="item", entity_name="旧图", prompt_text="x", storage_path=key,
            ))
        engine = SessionLocal.kw["bind"]
        writer = create_engine(engine.url, connect_args={"timeout": 1})

        def claim(conn, cursor, statement, params, context, many):
            if "UPDATE games SET updated_at = updated_at" not in statement:
                return
            alias.unlink()
            alias.symlink_to(paths[0])
            with Session(writer) as db, db.begin():
                db.add(SceneImage(
                    game_id=other, round_number=0, scene_description="新图", final_prompt="x", storage_path=key,
                ))

        event.listen(engine, "before_cursor_execute", claim)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", claim)
            writer.dispose()
        assert alias.samefile(paths[0])
        with SessionLocal() as db:
            assert db.get(Image, ids[0]) is not None


@pytest.mark.parametrize("after_first_file", [False, True])
@pytest.mark.parametrize("new_alias", [False, True])
def test_another_owner_claiming_a_path_after_rows_commit_keeps_the_file(
    slow_models, after_first_file, new_alias,
):
    with receipts.reader() as (game, user, _), receipts.reader() as (other, _, _):
        point, ids, paths = stage(game, 3)
        with SessionLocal() as db:
            stored = {i: db.get(Image, i).storage_path for i in ids}
        engine = SessionLocal.kw["bind"]
        writer = create_engine(engine.url, connect_args={"timeout": 1})
        deleting = committed = False
        claimed = None

        def mark_commit(conn):
            nonlocal committed
            committed = deleting

        def claim(conn, cursor, statement, params, context, many):
            nonlocal deleting, claimed
            if "DELETE FROM images" in statement:
                deleting = True
            elif committed and not claimed and statement.lstrip().upper().startswith("SELECT"):
                remaining = [key for key, path in zip(ids, paths) if path.exists()]
                if after_first_file and remaining == ids:
                    return
                key = remaining[-1]
                reference = stored[key]
                if new_alias:
                    storage = ImageStorageService()
                    reference = f"{other}/claimed.png"
                    alias = storage.get_full_path(reference)
                    alias.parent.mkdir(parents=True, exist_ok=True)
                    alias.symlink_to(storage.get_full_path(stored[key]))
                with Session(writer) as db, db.begin():
                    assert db.get(Image, key) is None
                    db.add(Image(
                        game_id=other, image_type="item", entity_name="副本", prompt_text="x",
                        image_id=key, storage_path="/old/data/images/" + reference,
                    ))
                claimed = key

        event.listen(engine, "commit", mark_commit)
        event.listen(engine, "before_cursor_execute", claim)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "commit", mark_commit)
            event.remove(engine, "before_cursor_execute", claim)
            writer.dispose()
        assert claimed and {key for key, p in zip(ids, paths) if p.exists()} == {claimed}


@pytest.mark.parametrize("reason", ["snapshot", "prune", "scene", "job", "portrait", "child", "changed"])
def test_protected_retirements_skip_global_path_scan(slow_models, reason):
    with receipts.reader() as (game, user, _):
        point, ids, paths = stage(game, 2)
        with SessionLocal.begin() as db:
            if reason == "prune":
                for week in range(2):
                    db.add(GameState(game_id=game, age=27, week=week, state_json={}))
            elif reason == "job":
                db.add(CollectionImageJob(
                    game_id=game, user_id=user, job_id="still-rendering", status="running",
                    active_key="new", request_digest="new", entity_type="item", name="木盒", redraw=True,
                ))
            elif reason == "portrait":
                db.add(PortraitImageGenerationJob(
                    game_id=game, user_id=user, request_json={}, status="queued",
                ))
            elif reason == "scene":
                db.add(SceneImage(
                    game_id=game, round_number=0, scene_description="桥", final_prompt="桥",
                    storage_path="bridge.png", referenced_images=ids,
                ))
            else:
                for key in ids:
                    row = db.get(Image, key)
                    if reason == "snapshot":
                        save_ref(db, StoredImage.capture(row), "item", row.entity_name)
                    elif reason == "child":
                        db.add(Image(
                            game_id=game, image_type="item", entity_name="衍生", prompt_text="x",
                            primary_image_id=key, storage_path=f"child-{key}.png",
                        ))
                    else:
                        row.version += 1

        engine = SessionLocal.kw["bind"]
        queries = []

        def record(conn, cursor, statement, params, context, many):
            queries.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            if reason == "prune":
                repo = StateRepository()
                repo.AUTO_SNAPSHOT_KEEP_COUNT = 1
                with SessionLocal() as db:
                    assert repo._prune_old_auto_snapshots(db, game) > 0
            else:
                assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        with SessionLocal() as db:
            assert db.query(Image).filter(Image.image_id.in_(ids)).count() == len(ids)
        assert all(path.exists() for path in paths)
        assert not any("scene_images.storage_path" in sql for sql in queries)
        assert not any("UPDATE games SET updated_at = updated_at" in sql for sql in queries)


@pytest.mark.parametrize("change", ["job", "row"])
def test_preflight_is_not_permission_to_release_a_new_owner(slow_models, change):
    with receipts.reader() as (game, user, _):
        point, ids, paths = stage(game, 1)
        engine = SessionLocal.kw["bind"]
        writer = create_engine(engine.url, connect_args={"timeout": 1})
        changed = False

        def replace_after_preflight(conn, cursor, statement, params, context, many):
            nonlocal changed
            if changed or "UPDATE games SET updated_at = updated_at" not in statement:
                return
            with Session(writer) as db, db.begin():
                if change == "job":
                    db.add(CollectionImageJob(
                        game_id=game, user_id=user, job_id="queued", status="queued",
                        active_key="new", request_digest="new", entity_type="item", name="木盒", redraw=True,
                    ))
                else:
                    row = db.get(Image, ids[0])
                    row.version += 1
                    row.metadata_json = {"_collection_retired": StoredImage.capture(row).fingerprint()}
            changed = True

        event.listen(engine, "before_cursor_execute", replace_after_preflight)
        try:
            assert get_game_db().delete_save_point(point, user)
        finally:
            event.remove(engine, "before_cursor_execute", replace_after_preflight)
            writer.dispose()
        assert changed and paths[0].exists()
        with SessionLocal() as db:
            assert db.get(Image, ids[0]) is not None
