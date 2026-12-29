"""Exercise snapshot ownership across card changes without calling image providers."""

from dataclasses import replace

import pytest
from sqlalchemy import event

from scripts.model_smoke import _create_owned_fixture
from src.database.models import (
    GameState, Image, PortraitCandidateBatch, PortraitImageGenerationJob, SessionLocal,
)
from src.database.save_point_repository import SavePointRepository
from src.database.state_repository import StateRepository
from src.game.state import PlayerState
from src.services.collection_service import CollectionService
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService
from src.services.portrait_candidate_jobs import _discard_stale_candidate_images
from tests.test_collection_snapshot_refs import asset, latest

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("kind,name", [("item", "木盒"), ("character", "友人"), ("landmark", "古桥")])
def test_redraw_keeps_only_saved_versions_on_deletion(tmp_path, kind, name, manual):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", **{kind + "s": {name: {}}})
    saved = asset(game, kind, name)
    if manual:
        assert SavePointRepository().create_save_point(game, user, player)
    else:
        assert StateRepository().save_game_progress(game, player)
    assert [ref["image_id"] for ref in latest(game)["images"]] == [saved.image_id]
    # Advance the active image as at redraw publication. No file or model I/O.
    with SessionLocal.begin() as db:
        db.get(Image, saved.image_id).is_active = False
    current = asset(game, kind, name)
    storage = ImageStorageService("local", tmp_path)
    with SessionLocal() as db:
        assert not saved.can_remove_file(db, storage)
        CollectionService(db)._delete_entity_image_records(game, kind, name)
        assert db.get(Image, current.image_id) is None
        assert not saved.reload(db).is_active
        assert not saved.can_remove_file(db, storage)


@pytest.mark.parametrize("mode", ["saved", "other_game", "reused_id", "legacy", "unsupported", "unreadable"])
def test_retention_uses_the_game_and_exact_fingerprint_with_no_prose_read(tmp_path, mode):
    user, game = _create_owned_fixture(language="zh")
    target = _create_owned_fixture(language="zh")[1] if mode == "other_game" else game
    original = asset(game, "item", "木盒")
    store = ImageStorageService("local", tmp_path)
    identity = replace(original, storage_path="retired.png") if mode == "reused_id" else original
    raw = {"version": 1, "images": [{
        "kind": "item", "name": "木盒", "image_id": identity.image_id,
        "fingerprint": identity.fingerprint(),
    }]}
    if mode in ("legacy", "unsupported"):
        raw = None if mode == "legacy" else {"version": 2}
    with SessionLocal.begin() as db:
        db.get(Image, original.image_id).is_active = False
        row = GameState(game_id=target, age=20, week=1, state_json={}, collection_images=raw)
        db.add(row)
        db.flush()
        if mode == "unreadable":
            db.connection().exec_driver_sql(
                "UPDATE game_states SET collection_images=? WHERE state_id=?", (b"\xfe", row.state_id)
            )
    queries = []
    with SessionLocal() as db:
        @event.listens_for(db.connection(), "before_cursor_execute")
        def track(conn, cursor, statement, params, ctx, many):
            if "FROM game_states" in statement:
                queries.append(statement)

        assert original.can_remove_file(db, store) == (mode in ("other_game", "reused_id", "legacy"))
    assert len(queries) == 1 and "state_json" not in queries[0]


@pytest.mark.parametrize("saved", [True, False])
def test_only_the_saved_portrait_survives_batch_cleanup(saved):
    user, game = _create_owned_fixture(language="zh")
    with SessionLocal() as db:
        job = PortraitImageGenerationJob(game_id=game, user_id=user, request_json={})
        db.add(job)
        db.flush()
        batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="generate")
        db.add(batch)
        db.commit()
        old = asset(game, "character", "陆明", "player_main", is_primary=True,
                    metadata_json={"batch_id": batch.batch_id})
        if saved:
            assert SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
        db.get(Image, old.image_id).is_active = False
        db.commit()
        _discard_stale_candidate_images(db, batch, ImageService)
        assert (old.reload(db) is not None) == saved


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("field,value", [
    ("created_at", "2027-02-29 16:30:00"), ("version", "v1"),
    ("entity_key", b"\x80"), ("metadata_json", "{"),
])
def test_unreadable_peer_cannot_release_a_saved_image_or_authorize_an_older_one(tmp_path, manual, field, value):
    from src.services.image.ownership import snapshot_image_ids

    user, game = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="苏卫", characters={"许远": {}}, items={"信物": {}, "空盒": {}})
    old = asset(game, "item", "信物", "item_信物")
    older_peer = asset(game, "character", "许远", "npc_许远")
    damaged = asset(game, "character", "许远", "npc_许远")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            f"UPDATE images SET {field}=CAST(? AS TEXT) WHERE image_id=?", (value, damaged.image_id)
        )
    marker = tmp_path / old.storage_path
    marker.write_bytes(b"saved item")
    points = SavePointRepository()
    if manual:
        key = points.create_save_point(game, user, state)
    else:
        assert StateRepository().save_game_progress(game, state)
        with SessionLocal() as db:
            key = db.query(GameState.state_id).filter_by(game_id=game).scalar()
    assert key
    with SessionLocal.begin() as db:
        db.get(Image, old.image_id).is_active = False
    new = asset(game, "item", "信物", "item_信物")
    storage = ImageStorageService("local", tmp_path)
    with SessionLocal() as db:
        ImageService(db, storage_service=storage).delete_image_files([old])
        assert marker.read_bytes() == b"saved item"
        assert snapshot_image_ids(db, game, [old, new, older_peer, damaged]) == {old.image_id}
    source, payload = points.select_save_point(key, user)
    assert [(ref.image_id, ref.fingerprint) for ref in source.images] == [(old.image_id, old.fingerprint())]
    assert "collection_images" not in payload
    assert source.knows_collection_card("item", "信物")
    assert source.knows_collection_card("item", "空盒")
    assert not source.knows_collection_card("character", "许远")
    assert "许远" not in str(latest(game)["unknown"])
    if manual:
        assert points.delete_save_point(key, user)
        with SessionLocal() as db:
            ImageService(db, storage_service=storage).delete_image_files([old])
            assert not marker.exists() and new.reload(db).is_active
