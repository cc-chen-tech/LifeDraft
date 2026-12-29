"""Ownership rules for named collection images and standalone gallery locations."""

import json
from typing import Any, Iterator, Optional

from sqlalchemy import LargeBinary, Text, and_, case, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.database.models import Image, PortraitCandidateBatch, PortraitCandidateSlot, PortraitSelection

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


def _card_metadata(encoded: Any) -> tuple[bool, Any]:
    try:
        metadata = json.loads(encoded) if encoded is not None else None
    except (ValueError, RecursionError):
        return False, None
    # Nested scope markers cannot form a reliable StoredImage fingerprint.
    if metadata is not None and not isinstance(metadata, dict):
        return False, None
    if isinstance(metadata, dict) and any(
        isinstance(metadata.get(k), (list, dict))
        for k in ("batch_id", "slot_index", "origin_revision")
    ):
        return False, None
    return True, metadata


def visible_card_images(
    db: Session, game_id: int, *, player_name: str,
    image_type: Optional[str] = None, entity_name: Optional[str] = None,
    for_write: bool = False,
) -> Iterator[tuple[str, str, Image]]:
    """One eligible image per card, shared by the reader and the locked snapshot."""
    selected = PortraitSelection.image_id
    portrait = and_(Image.image_type == "character", Image.entity_key == "player_main")
    # SQLite may contain legacy non-boolean flags. Rank and admit with the
    # same SQL predicate instead of converting arbitrary values to Python bool.
    primary = Image.is_primary.is_(True)
    priority = case(
        (portrait & (Image.image_id == selected), 2),
        (portrait & primary, 1),
        else_=0,
    )
    # Legacy SQLite JSON columns can contain arbitrary bytes. Do not let the
    # ORM decode an unrelated corrupt image while committing a story.
    raw = (
        sql_cast(Image.metadata_json, LargeBinary)
        if db.get_bind().dialect.name == "sqlite"
        else sql_cast(Image.metadata_json, Text)
    )
    role = image_role(image_type) if image_type else or_(
        image_role("character"), image_role("item"), image_role("landmark")
    )
    # Read fresh scalars without refreshing ORM objects a caller may be editing.
    fields = (
        "image_id", "game_id", "image_type", "entity_key", "entity_name", "is_primary",
        "storage_path", "storage_type", "created_at", "version",
    )
    # Slot rows are authoritative even for old batch images that carry no
    # metadata. Resolve them in the same statement, scoped to this game.
    ready = select(PortraitCandidateSlot.image_id).join(
        PortraitCandidateBatch, PortraitCandidateSlot.batch_id == PortraitCandidateBatch.batch_id
    ).where(
        PortraitCandidateBatch.game_id == game_id,
        PortraitCandidateSlot.status == "ready",
        PortraitCandidateSlot.image_id.isnot(None),
    )
    images = (
        db.query(
            *(getattr(Image, field) for field in fields if field != "is_primary"),
            primary.label("is_primary"),
            selected.label("chosen"), raw.label("encoded"), Image.image_id.in_(ready).label("in_slot"),
        )
        .select_from(Image)
        .outerjoin(PortraitSelection, PortraitSelection.game_id == Image.game_id)
        .filter(Image.game_id == game_id, Image.is_active.is_(True), role)
        .order_by(priority.desc(), Image.created_at.desc(), Image.image_id.desc())
    )
    if entity_name is not None:
        images = images.filter(Image.entity_name == entity_name)

    seen = set()
    ambiguous = set()
    for image in images:
        kind = "landmark" if image.image_type == "location" else str(image.image_type)
        name = str(image.entity_name)
        if (kind, name) in seen:
            continue
        usable, metadata = _card_metadata(image.encoded)
        if kind == "character":
            key = image.entity_key or ""
            if not isinstance(key, str):
                continue
            # Candidate provenance belongs to this game's protagonist even
            # when a legacy key is absent or an NPC reuses the previous name.
            candidate = image.in_slot or (
                isinstance(metadata, dict) and metadata.get("batch_id") is not None
            )
            if name == player_name:
                # Only a chosen or primary batch candidate belongs on the
                # player's card. Preserve legacy unkeyed art for either role.
                if key.startswith("npc_"):
                    continue
                # Old candidate batches may have missing or pre-player_main keys.
                if image.chosen != image.image_id and not image.is_primary:
                    if candidate:
                        continue
                    if key == "player_main" and not usable:
                        # This could be either legacy art or an unselected candidate.
                        # Keep looking for a usable card before authorizing a new job.
                        ambiguous.add((kind, name))
                        continue
            elif key == "player_main" or candidate:
                continue
        # Establish ownership before reserving this slot. A broken selection
        # leaves it blank, never promoting an older image in its place.
        seen.add((kind, name))
        if not usable:
            if for_write:
                from src.services.image.ownership import ImageWriteConflict

                raise ImageWriteConflict()
            continue
        snapshot = Image(
            **{field: getattr(image, field) for field in fields}, metadata_json=metadata, is_active=True,
        )
        yield "player" if kind == "character" and name == player_name else kind, name, snapshot
    if for_write and ambiguous - seen:
        from src.services.image.ownership import ImageWriteConflict

        raise ImageWriteConflict()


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
