"""Immutable identities for images crossing provider calls or database commits."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
from typing import Iterable, Optional, cast

from sqlalchemy.orm import Session

from src.database.collection_snapshot import decode_collection_images, encoded_collection_images
from src.database.models import Game, GameState, Image, PortraitCandidateSlot, PortraitSelection, SceneImage
from src.database.state_repository import StateRepository
from src.services.image import ImageServiceError
from src.services.image_storage import ImageStorageService


logger = logging.getLogger(__name__)


def lock_image_game(db: Session, game_id: int) -> bool:
    # Share the scene publication lock. A regular ORM update would also
    # change games.updated_at and move this save to the top of the list.
    return StateRepository._lock_game_for_projection_merge(db, game_id) is not None


class ImageWriteConflict(ImageServiceError):
    """The requested portrait or its game changed after authorization."""

    def __init__(self) -> None:
        super().__init__("原图片已变更，请刷新后重试")


@dataclass(frozen=True)
class StoredImage:
    image_id: int
    game_id: int
    image_type: str
    entity_key: Optional[str]
    storage_path: str
    storage_type: str
    created_at: Optional[datetime]
    version: Optional[int]
    scope: str

    @classmethod
    def capture(cls, image: Image) -> StoredImage:
        metadata: dict[str, object] = image.metadata_json if isinstance(image.metadata_json, dict) else {}
        return cls(
            cast(int, image.image_id), cast(int, image.game_id), str(image.image_type),
            cast(Optional[str], image.entity_key), str(image.storage_path),
            str(image.storage_type or "local"), cast(Optional[datetime], image.created_at),
            cast(Optional[int], image.version),
            json.dumps([metadata.get(key) for key in ("batch_id", "slot_index", "origin_revision")]),
        )

    def fingerprint(self) -> str:
        data = json.dumps(asdict(self), default=str, sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    def reload(self, db: Session, *, for_update: bool = False) -> Optional[Image]:
        """A refreshed ORM object may be a different row at the same primary key."""
        current = db.get(Image, self.image_id, populate_existing=True, with_for_update=for_update)
        if current is None or self.capture(current) != self:
            return None
        return current

    def can_remove_file(self, db: Session, storage: ImageStorageService) -> bool:
        """Keep a file if any other row or active image may still use it."""
        return _unreferenced(db, storage, self.storage_path, self.storage_type, self)


def snapshot_image_ids(db: Session, game_id: int, images: Iterable[StoredImage]) -> set[int]:
    """Keep exact identities, including inactive images in an earlier branch."""
    candidates = {
        image.image_id: image.fingerprint() for image in images
        if image.game_id == game_id and image.image_id is not None
        and image.image_type in ("character", "item", "location", "landmark")
    }
    if not candidates:
        return set()
    retained: set[int] = set()
    snapshots = db.query(encoded_collection_images(db)).filter(
        GameState.game_id == game_id, GameState.collection_images.isnot(None)
    )
    for (raw,) in snapshots.yield_per(128):
        refs = decode_collection_images(raw)
        if refs is None:
            # A newer format may reference any of these files.
            return set(candidates)
        retained.update(
            ref.image_id for ref in refs if candidates.get(ref.image_id) == ref.fingerprint
        )
        if len(retained) == len(candidates):
            break
    return retained


def delete_unreferenced_file(
    db: Session,
    storage: ImageStorageService,
    path: str,
    storage_type: str,
    *,
    retired: Optional[StoredImage] = None,
) -> None:
    """Best-effort cleanup of an old image or an unpublished render."""
    try:
        if _unreferenced(db, storage, path, storage_type, retired):
            storage.delete_image(path, storage_type)
    except Exception as exc:
        logger.warning("Could not clean up image file: %s", type(exc).__name__)


def _unreferenced(
    db: Session,
    storage: ImageStorageService,
    path: str,
    storage_type: str,
    retired: Optional[StoredImage],
) -> bool:
    key = storage.deletion_key(path, storage_type)
    if not key:
        return False
    if retired and snapshot_image_ids(db, retired.game_id, [retired]):
        return False
    # A file may be shared by a different game, a migrated path or another
    # kind of record. Never exempt a row just because the path matches.
    matches = storage.reference_matcher(key, storage_type)
    references = db.query(Image.image_id, Image.storage_path)
    scenes = db.query(SceneImage.storage_path)
    if storage_type == "oss":
        # An object key always retains its filename. A local symbolic link
        # can have any name. Stream only IDs and paths for the local check.
        filename = Path(key).name
        references = references.filter(Image.storage_path.endswith(filename, autoescape=True))
        scenes = scenes.filter(SceneImage.storage_path.endswith(filename, autoescape=True))
    for image_id, reference in references.yield_per(256):
        if retired is not None and image_id == retired.image_id:
            current = retired.reload(db)
            if current is not None and not current.is_active:
                continue
        if matches(str(reference)):
            return False
    if retired is not None and retired.image_id is not None:
        if db.query(PortraitCandidateSlot).filter_by(image_id=retired.image_id).first():
            return False
        if db.query(PortraitSelection).filter_by(image_id=retired.image_id).first():
            return False
    return not any(
        matches(str(reference))
        for (reference,) in scenes.yield_per(256)
    )


@dataclass(frozen=True)
class ImageWriteOrigin:
    """Snapshot of the image and game authorized by the request."""

    image: StoredImage
    owner_id: Optional[int]
    game_created_at: Optional[datetime]

    @classmethod
    def capture(cls, image: Image, game: Game) -> ImageWriteOrigin:
        return cls(StoredImage.capture(image), cast(Optional[int], game.user_id),
                   cast(Optional[datetime], game.created_at))

    def matches_game(self, db: Session) -> bool:
        current = db.query(Game.user_id, Game.created_at).filter_by(game_id=self.image.game_id).first()
        return current is not None and tuple(current) == (self.owner_id, self.game_created_at)

    def reload(self, db: Session, *, for_update: bool = False) -> Optional[Image]:
        if not self.matches_game(db):
            return None
        return self.image.reload(db, for_update=for_update)
