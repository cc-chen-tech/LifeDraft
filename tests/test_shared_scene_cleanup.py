"""Shared files survive redraws and publication races across independent saves."""

import asyncio

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from scripts.model_smoke import _create_owned_fixture
from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES
from src.api.deps import create_token
from src.database.models import Image, SceneImage, SessionLocal
from src.game.state import PlayerState
from src.services.collection_service import CollectionService
from src.services.image import ImageServiceError
from src.services.image.scene_source import SceneVersionConflict, commit_scene
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService
from tests import test_collection_image_receipts as receipts

slow_models = receipts.slow_models
pytestmark = pytest.mark.integration


@pytest.fixture
def resources(slow_models):
    slow_models[1].set()
    _, game = _create_owned_fixture(language="zh")
    _, other = _create_owned_fixture(language="zh")
    with SessionLocal() as db:
        yield ImageService(db), game, other


def picture(game, kind, path):
    if kind == "round_scene":
        return SceneImage(
            game_id=game, week=0, round_number=0, stage="event",
            storage_type="local", storage_path=path,
            scene_description="桥头", final_prompt="桥头",
        )
    return Image(
        game_id=game, image_type=kind, entity_name="木盒", entity_key=kind,
        storage_type="local", storage_path=path, metadata_json={"scene_description": "桥头"},
        prompt_text="桥头", is_active=True,
    )


def redraw(service, game, kind, current):
    args = dict(game_id=game, story_text="过桥。", character_settings={}, player_name="林岚", user_prompt="天晴")
    if kind == "round_scene":
        return service.regenerate_round_scene_image(
            **args, round_number=0, current_scene_id=current.scene_id,
        )
    if kind == "opening_illustration":
        return service.regenerate_opening_illustration(
            **args, player_image_id=None, current_illustration_id=current.image_id,
        )
    state = PlayerState(player_name="林岚", age=27, items={"木盒": {"name": "木盒"}})
    result = CollectionService(service.db).regenerate_item_image(game, "木盒", "天晴", state)
    return service.db.get(Image, result)


@pytest.mark.parametrize("kind", ["round_scene", "opening_illustration", "item"])
@pytest.mark.parametrize("shared", ["round_scene", "character", None])
def test_redraw_keeps_other_saves_files(resources, kind, shared):
    service, game, other = resources
    db, storage = service.db, service.storage_service
    path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "木盒")
    original = storage.get_full_path(path)
    current = picture(game, kind, path)
    db.add(current)
    if shared:
        db.add(picture(other, shared, str(original)))
    db.commit()

    updated = redraw(service, game, kind, current)
    assert updated.storage_path != path and storage.get_full_path(updated.storage_path).exists()
    assert original.exists() == bool(shared)


@pytest.mark.parametrize("kind", ["round_scene", "opening_illustration", "item"])
@pytest.mark.parametrize("shared", ["round_scene", "character"])
@pytest.mark.parametrize("migrated", [False, True])
def test_redraw_keeps_other_saves_symlink_target(resources, kind, shared, migrated):
    service, game, other = resources
    db, storage = service.db, service.storage_service
    path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "桥")
    original = storage.get_full_path(path)
    alias = f"{other}/linked/another-name.png"
    link = storage.get_full_path(alias)
    link.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = original.read_bytes()
    link.symlink_to(original.resolve())
    current = picture(game, kind, path)
    if migrated:
        alias = "/old/data/images/" + alias
    db.add_all([current, picture(other, shared, alias)])
    db.commit()

    updated = redraw(service, game, kind, current)
    assert updated.storage_path != path
    assert link.is_symlink() and link.read_bytes() == original_bytes


@pytest.mark.parametrize("stale", [True, False])
@pytest.mark.parametrize("shared", ["round_scene", "character", None])
def test_discard_scene_preserves_published_paths(resources, stale, shared):
    service, game, other = resources
    db, storage = service.db, service.storage_service
    path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, "round_scene", "桥")
    winner = picture(game, "round_scene", "winner.png")
    db.add(winner)
    if shared:
        db.add(picture(other, shared, "/legacy/data/images/" + path))
    db.commit()

    candidate = picture(game, "round_scene", path)
    if stale:
        candidate.source_key = "superseded"
        with pytest.raises(SceneVersionConflict):
            commit_scene(db, storage, candidate)
    else:
        assert commit_scene(db, storage, candidate).scene_id == winner.scene_id
    assert storage.get_full_path(path).exists() == bool(shared)


@pytest.mark.parametrize("kind", ["round_scene", "opening_illustration"])
@pytest.mark.parametrize("shared", [True, False])
def test_superseded_redraw_preserves_the_winners_file(resources, kind, shared):
    service, game, other = resources
    db, storage = service.db, service.storage_service
    old, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "原图")
    current = picture(game, kind, old)
    db.add(current)
    db.commit()
    engine = db.get_bind()
    rival = create_engine(engine.url, connect_args={"timeout": 1})
    candidate = None

    def publish(conn, cursor, statement, params, ctx, many):
        nonlocal candidate
        if candidate is not None or not statement.startswith("UPDATE "):
            return
        # Claim the generated path independently before the service takes its write lock.
        root = storage.get_full_path(old).parent
        candidate, = [p for p in root.iterdir() if p != storage.get_full_path(old)]
        with Session(rival) as writer, writer.begin():
            if kind == "round_scene":
                writer.query(SceneImage).filter_by(game_id=game).update({"storage_path": "winner.png"})
            else:
                writer.query(Image).filter_by(game_id=game).update({"is_active": False})
                writer.add(picture(game, kind, "winner.png"))
            if shared:
                writer.add(picture(other, "character", str(candidate)))

    event.listen(engine, "before_cursor_execute", publish)
    try:
        with pytest.raises(ImageServiceError, match="已变更"):
            redraw(service, game, kind, current)
    finally:
        event.remove(engine, "before_cursor_execute", publish)
        rival.dispose()
    assert storage.get_full_path(old).exists()
    assert candidate and candidate.exists() == shared


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["round_scene", "opening_illustration"])
@pytest.mark.parametrize("change", ["path", "created", "slot", "none", "legacy"])
async def test_redraw_must_still_own_the_original_row(slow_models, kind, change):
    started, release, expired = slow_models
    user, game = _create_owned_fixture(language="zh")
    storage = ImageStorageService()
    path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "原图")
    opening = kind == "opening_illustration"
    model = Image if opening else SceneImage
    replaced = change not in ("none", "legacy")
    with SessionLocal.begin() as db:
        original = picture(game, kind, path)
        db.add(original)
        db.flush()
        row_id = original.image_id if opening else original.scene_id
        if change == "legacy":
            # Older SQLite writers stored timestamps without fractional seconds.
            table = model.__tablename__
            db.execute(text(f"UPDATE {table} SET created_at = '2024-01-01 00:00:00'"))

    route = "opening-illustration" if opening else "scene"
    payload = dict(game_id=game, story_text="过桥。", player_name="林岚", user_prompt="天晴")
    if opening:
        payload["current_illustration_id"] = row_id
    else:
        payload.update(current_scene_id=row_id, round_number=0)

    other = create_engine(SessionLocal.kw["bind"].url)
    async with receipts.asgi({"Authorization": f"Bearer {create_token(user)}"}) as client:
        request = asyncio.create_task(client.post(f"/api/images/{route}/regenerate", json=payload))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            if replaced:
                with Session(other) as db, db.begin():
                    old = db.get(model, row_id)
                    if change == "path":
                        path, _ = storage.save_image(_LOCAL_E2E_IMAGE_BYTES, game, kind, "新图")
                    replacement = picture(game, kind, path)
                    if change != "created":
                        replacement.created_at = old.created_at
                    if change == "slot":
                        if opening:
                            replacement.version = old.version + 1
                        else:
                            replacement.stage = "result"
                    db.delete(old)
                    db.flush()
                    db.add(replacement)
                    db.flush()
                    assert (replacement.image_id if opening else replacement.scene_id) == row_id
        finally:
            other.dispose()
            release.set()
            result = await request
    assert not expired.is_set()
    assert result.status_code == (409 if replaced else 200)
    if replaced:
        with SessionLocal() as db:
            row = db.get(model, row_id)
            assert row.storage_path == path and storage.get_full_path(path).exists()
            assert db.query(model).count() == 1
            assert not opening or row.is_active
