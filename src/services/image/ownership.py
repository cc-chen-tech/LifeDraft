"""Immutable identities for images crossing provider calls or database commits."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
from typing import Optional, cast

from sqlalchemy.orm import Session

from src.database.models import Game, Image, PortraitCandidateSlot, PortraitSelection, SceneImage
from src.database.state_repository import StateRepository
from src.services.image import ImageServiceError
from src.services.image_storage import ImageStorageService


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
        key = storage.deletion_key(self.storage_path, self.storage_type)
        if not key:
            return False
        # Narrow results by the filename without interpreting SQL wildcards.
        # The path prefix may refer to another installation of this store.
        filename = Path(key).name
        references = db.query(Image).filter(
            Image.storage_path.endswith(filename, autoescape=True)
        ).populate_existing()
        for row in references:
            if not row.is_active and self.capture(row) == self:
                continue
            if storage.references_key(str(row.storage_path), key, self.storage_type):
                return False
        if db.query(PortraitCandidateSlot).filter_by(image_id=self.image_id).first():
            return False
        if db.query(PortraitSelection).filter_by(image_id=self.image_id).first():
            return False
        scenes = db.query(SceneImage.storage_path).filter(
            SceneImage.storage_path.endswith(filename, autoescape=True)
        )
        return not any(
            storage.references_key(str(path), key, self.storage_type) for (path,) in scenes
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
