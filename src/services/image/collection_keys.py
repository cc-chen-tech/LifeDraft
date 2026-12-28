"""Ownership rules for named collection images and standalone gallery locations."""

from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.database.models import Image

LANDMARK_PREFIX = "landmark_"


def image_role(kind: str) -> ColumnElement[bool]:
    # Both callers render a location. Only the dedicated key or the legacy
    # landmark type without a key proves collection ownership. Neither a name
    # match nor a saved image_generated flag establishes ownership.
    key = Image.entity_key
    if kind == "landmark":
        return or_(
            and_(
                Image.image_type.in_(("location", "landmark")),
                key == LANDMARK_PREFIX + Image.entity_name,
            ),
            and_(Image.image_type == "landmark", or_(key.is_(None), key == "")),
        )
    if kind == "location":
        return and_(
            Image.image_type == "location",
            or_(key.is_(None), key == "", key == "location_" + Image.entity_name),
        )
    return Image.image_type == kind


def active_named_image(db: Session, game_id: int, kind: str, name: str) -> Optional[Image]:
    query = db.query(Image).filter(
        Image.game_id == game_id,
        Image.entity_name == name,
        image_role(kind),
        Image.is_active.is_(True),
    )
    if kind == "landmark":
        # Version numbers of legacy and dedicated images are unrelated.
        return query.order_by(Image.created_at.desc(), Image.image_id.desc()).first()
    return query.order_by(Image.version.desc()).first()
