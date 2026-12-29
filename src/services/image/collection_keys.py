"""Ownership rules for named collection images and standalone gallery locations."""

from typing import Any, Optional

from sqlalchemy import and_, func, or_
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


def collection_cards(payload: dict[str, Any]) -> dict[str, set[str]]:
    """Use the same exact names as collection cards, including legacy cast lists."""
    def mapping(value: object) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    cards = {kind: set(mapping(payload.get(kind + "s"))) for kind in ("character", "item", "landmark")}
    settings = mapping(payload.get("character_settings"))
    relationships = settings.get("relationships")
    people = relationships if isinstance(relationships, list) else mapping(relationships).get("key_people")
    family = mapping(settings.get("family")).get("family_members")
    for group in (people, family):
        if isinstance(group, list):
            for entry in group:
                name = mapping(entry).get("name")
                if isinstance(name, str) and name:
                    cards["character"].add(name)
    excluded = mapping(payload.get("collection_exclusions"))
    for kind, names in cards.items():
        removed = excluded.get(kind + "s")
        if isinstance(removed, list):
            names.difference_update(name for name in removed if isinstance(name, str))
    player = payload.get("player_name") or settings.get("player_name")
    cards["player"] = set()
    if isinstance(player, str) and player:
        cards["character"].discard(player)
        cards["player"] = {player}
    return cards


def origin_image_scope(previous: Optional[dict[str, Any]]) -> ColumnElement[bool]:
    """Limit an era change to the previous collection, not the whole gallery."""
    primary = and_(Image.image_type == "character", Image.entity_key == "player_main")
    if previous is None:
        return primary
    cards = collection_cards(previous)
    return or_(
        primary,
        and_(image_role("character"), Image.entity_name.in_(cards["character"])),
        and_(
            image_role("character"), Image.entity_name.in_(cards["player"]),
            or_(Image.entity_key.is_(None), func.substr(Image.entity_key, 1, 4) != "npc_"),
        ),
        and_(image_role("item"), Image.entity_name.in_(cards["item"])),
        and_(image_role("landmark"), Image.entity_name.in_(cards["landmark"])),
    )
