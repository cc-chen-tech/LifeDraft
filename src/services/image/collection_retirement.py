"""Deferred cleanup for collection images that still belonged to a save point."""

import logging
from typing import Iterable, Optional, Sequence, cast

from sqlalchemy import case, func, or_, select, union_all
from sqlalchemy.orm import InstrumentedAttribute, Session, defer

from src.database.models import (
    CollectionImageJob, Image, PortraitCandidateSlot, PortraitImageGenerationJob, PortraitSelection, SceneImage,
)
from src.services.image.ownership import (
    StoredImage, delete_released_files, lock_image_game, prepare_local_paths,
    retirement_files, snapshot_image_ids, unshared_locked_images,
)
from src.services.image_storage import ImageStorageService

logger = logging.getLogger(__name__)
_MARK = "_collection_retired"
_BATCH = 64
_PREFIXES = {"item": "item", "character": "npc", "location": "landmark", "landmark": "landmark"}


def _owned(row: Image) -> bool:
    prefix = _PREFIXES.get(str(row.image_type))
    return prefix is not None and str(row.entity_key) == f"{prefix}_{row.entity_name}"


def retire_collection_images(db: Session, game_id: int, images: Sequence[Image]) -> list[StoredImage]:
    """Record the reason for retirement in the same transaction as the visible change."""
    return retire_card_rows(db, game_id, ((image, image) for image in images))


def retire_card_rows(
    db: Session, game_id: int, rows: Iterable[tuple[Image, Optional[Image]]],
) -> list[StoredImage]:
    """Detach even unreadable rows, but never free a file on an uncertain identity."""
    known = []
    for row, image in rows:
        if image is None:
            row.is_active = False
            continue
        known.append((row, image, StoredImage.capture(image)))
    retained = snapshot_image_ids(db, game_id, (asset for _, _, asset in known))
    for row, image, asset in known:
        if image.is_active and asset.image_id in retained and _owned(image):
            metadata = image.metadata_json
            if metadata is None or isinstance(metadata, dict):
                setattr(row, "metadata_json", {**(metadata or {}), _MARK: asset.fingerprint()})
        row.is_active = False
    return [asset for _, _, asset in known if asset.image_id not in retained]


def _unlinked(db: Session, game_id: int, assets: list[StoredImage]) -> list[StoredImage]:
    """Read the saved manifests once per phase. Bound SQL parameters even for a large rewind."""
    held = snapshot_image_ids(db, game_id, assets)
    if len(held) == len(assets):
        return []
    scenes = {
        str(ref)
        for (ids,) in db.query(SceneImage.referenced_images).filter_by(game_id=game_id)
        for ref in (ids or [])
    }
    remaining = [a for a in assets if a.image_id not in held and str(a.image_id) not in scenes]
    eligible: list[StoredImage] = []
    for start in range(0, len(remaining), _BATCH):
        batch = remaining[start:start + _BATCH]
        ids = [a.image_id for a in batch]
        # Four bounded ID sets, one round trip. Any one of these references
        # protects the image, including a reference from a different game.
        linked = set(db.execute(union_all(*(
            select(column).where(column.in_(ids))
            for column in (
                Image.primary_image_id, PortraitImageGenerationJob.image_id,
                PortraitCandidateSlot.image_id, PortraitSelection.image_id,
            )
        ))).scalars())
        eligible.extend(a for a in batch if a.image_id not in linked)
    return eligible


def _eligible(db: Session, game_id: int, *, locked: bool) -> dict[StoredImage, Image]:
    marker = Image.metadata_json[_MARK].as_string()
    if db.get_bind().dialect.name == "sqlite":
        marker = case((func.json_valid(Image.metadata_json), marker))
    retired = db.query(Image).filter(
        Image.game_id == game_id, Image.is_active.is_(False), marker.isnot(None),
    )
    if locked:
        retired = retired.populate_existing().with_for_update()
    rows = retired.options(defer(cast(InstrumentedAttribute[str], Image.prompt_text))).all()
    if not rows:
        return {}

    pending = ("queued", "running")
    if db.query(CollectionImageJob.game_id).filter(
        CollectionImageJob.game_id == game_id, or_(
            CollectionImageJob.active_key.isnot(None), CollectionImageJob.status.in_(pending),
        ),
    ).union_all(db.query(PortraitImageGenerationJob.game_id).filter(
        PortraitImageGenerationJob.game_id == game_id, PortraitImageGenerationJob.status.in_(pending),
    )).first():
        return {}

    owned: dict[StoredImage, Image] = {}
    for row in rows:
        if _owned(row) and isinstance(row.metadata_json, dict):
            asset = StoredImage.capture(row)
            if row.metadata_json.get(_MARK) == asset.fingerprint():
                owned[asset] = row
    return {asset: owned[asset] for asset in _unlinked(db, game_id, list(owned))}


def _release(db: Session, game_id: int) -> None:
    # A manual point may keep an image for many automatic saves. Rule out
    # protected rows before resolving paths across every game or taking a lock.
    candidates = set(_eligible(db, game_id, locked=False))
    if not candidates:
        return
    storage = ImageStorageService()
    if any(asset.storage_type == "local" for asset in candidates):
        local_paths = prepare_local_paths(db, storage)
    else:
        db.rollback()
        local_paths = {}
    if not lock_image_game(db, game_id):
        return

    # Preflight can only exclude. Read identities, pending jobs and references
    # again under the game lock, and do not admit replacements by reused ID.
    owned = _eligible(db, game_id, locked=True)
    eligible = [asset for asset in owned if asset in candidates]
    released = [
        asset for start in range(0, len(eligible), _BATCH)
        for asset in unshared_locked_images(db, storage, eligible[start:start + _BATCH], local_paths)
    ]
    files = retirement_files(db, storage, released)
    for asset in files:
        db.delete(owned[asset])
    db.commit()
    # New references and path aliases may have appeared at commit.
    if files:
        remaining = _unlinked(db, game_id, list(files))
        delete_released_files(db, storage, {asset: files[asset] for asset in remaining})


def release_retired_images(after_commit: Session, game_id: int) -> None:
    """A cleanup failure must never undo a save or make its deletion appear to fail."""
    try:
        with Session(after_commit.get_bind()) as db:
            _release(db, game_id)
    except Exception as error:
        logger.warning("Collection image cleanup deferred: %s", type(error).__name__)
