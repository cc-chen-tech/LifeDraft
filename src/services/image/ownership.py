"""Immutable identities for images crossing provider calls or database commits."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
from typing import Optional, cast

from sqlalchemy.orm import Session

from src.database.models import Image, PortraitCandidateSlot, PortraitSelection, SceneImage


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

    def reload(self, db: Session) -> Optional[Image]:
        """A refreshed ORM object may be a different row at the same primary key."""
        current = db.get(Image, self.image_id, populate_existing=True)
        if current is None or self.capture(current) != self:
            return None
        return current

    def can_remove_file(self, db: Session) -> bool:
        """Keep a file if any other row or active image may still use it."""
        references = db.query(Image).filter_by(storage_path=self.storage_path).populate_existing()
        if any(row.is_active or self.capture(row) != self for row in references):
            return False
        if db.query(PortraitCandidateSlot).filter_by(image_id=self.image_id).first():
            return False
        if db.query(PortraitSelection).filter_by(image_id=self.image_id).first():
            return False
        return db.query(SceneImage.scene_id).filter_by(storage_path=self.storage_path).first() is None
