"""Ownership rules for named collection images and standalone gallery locations."""

import json
from datetime import datetime
from typing import Any, Iterator, Optional, cast

from sqlalchemy import LargeBinary, Text, and_, case, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import InstrumentedAttribute, Query, Session, load_only
from sqlalchemy.sql.elements import ColumnElement

from src.database.collection_snapshot import CardVisibility, branch_visibility, card_key
from src.database.models import (CollectionImageJob, Image, PortraitCandidateBatch,
                                 PortraitCandidateSlot, PortraitSelection)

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


_CARD_SCALARS = ("entity_name", "entity_key", "storage_path", "storage_type", "created_at", "version")


def _card_scalars(sqlite: bool) -> Iterator[Any]:
    # SQLite can contain invalid UTF-8 even in TEXT columns. Reading one such
    # value as text raises a database error before we can inspect any row.
    for field in _CARD_SCALARS:
        column = getattr(Image, field)
        if sqlite and field == "entity_name":
            column = case((func.typeof(column) == "text", column))
        yield sql_cast(column, LargeBinary).label(field) if sqlite else column
    if sqlite:
        # A BLOB must not be reinterpreted as the name or path of a valid card.
        yield and_(*(
            func.typeof(getattr(Image, field)).in_(("integer" if field == "version" else "text", "null"))
            for field in _CARD_SCALARS
        )).label("valid_types")


def _card_values(image: Any, sqlite: bool) -> dict[str, Any]:
    values = {field: getattr(image, field) for field in _CARD_SCALARS}
    if sqlite:
        if not image.valid_types:
            raise ValueError("invalid legacy card storage class")
        for field, raw in values.items():
            if raw is not None:
                values[field] = raw.decode("utf-8")
        if values["created_at"] is not None:
            values["created_at"] = datetime.fromisoformat(values["created_at"])
        if values["version"] is not None:
            values["version"] = int(values["version"])
    return values


def card_query(db: Session, rows: Query[Image]) -> Query[Any]:
    """Read the editable ID and the same safe scalar projection used on the cards."""
    sqlite = db.get_bind().dialect.name == "sqlite"
    raw = sql_cast(Image.metadata_json, LargeBinary) if sqlite else sql_cast(Image.metadata_json, Text)
    return rows.options(load_only(cast(InstrumentedAttribute[int], Image.image_id))).add_columns(
        Image.game_id, Image.image_type, *_card_scalars(sqlite), raw.label("encoded"),
        Image.is_active.is_(True).label("active"), Image.is_primary.is_(True).label("primary"),
    )


def card_identity(db: Session, row: Any) -> Optional[Image]:
    usable, metadata = _card_metadata(row.encoded)
    if not usable:
        return None
    try:
        fields = _card_values(row, db.get_bind().dialect.name == "sqlite")
    except ValueError:
        return None
    return Image(
        **fields, image_id=row[0].image_id, game_id=row.game_id, image_type=row.image_type,
        metadata_json=metadata, is_active=row.active, is_primary=row.primary,
    )


def locked_card_rows(db: Session, rows: Query[Image]) -> Iterator[tuple[Image, Optional[Image]]]:
    """Lock by ID. Only decoded media may authorize file cleanup or reactivation."""
    for row in card_query(db, rows).with_for_update():
        yield row[0], card_identity(db, row)


_LEGACY_CARD = "_legacy_character_card"


def _role_proof(role: str, image: Image) -> list[str]:
    from src.services.image.ownership import StoredImage

    return [role, card_key(role, str(image.entity_name)), StoredImage.capture(image).fingerprint()]


def _observed_role(image: Image) -> Optional[str]:
    """A previous winner can rule out a different role, never confer read access."""
    if not isinstance(image.metadata_json, dict):
        return None
    proof = image.metadata_json.get(_LEGACY_CARD)
    if isinstance(proof, list) and len(proof) == 3 and proof[0] in ("player", "character"):
        if proof == _role_proof(proof[0], image):
            return str(proof[0])
    return None


def visible_card_images(
    db: Session, game_id: int, *, player_name: str,
    image_type: Optional[str] = None, entity_name: Optional[str] = None,
    for_write: bool = False, snapshot_cards: Optional[dict[str, set[str]]] = None,
    unknown_cards: Optional[set[tuple[str, Optional[str]]]] = None,
    scope: Optional[CardVisibility] = None, branch: Optional[str] = None,
) -> Iterator[tuple[str, str, Image]]:
    """One eligible image per card, shared by the reader and the locked snapshot."""
    if branch and branch != "original":
        scope = branch_visibility(db, game_id, branch)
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
    sqlite = db.get_bind().dialect.name == "sqlite"
    raw = (
        sql_cast(Image.metadata_json, LargeBinary)
        if sqlite
        else sql_cast(Image.metadata_json, Text)
    )
    role = image_role(image_type) if image_type else or_(
        image_role("character"), image_role("item"), image_role("landmark")
    )
    # A damaged place key can prove neither ownership nor absence. Include
    # these as evidence only when saving landmarks. Do not admit gallery art.
    observe_places = unknown_cards is not None and bool(snapshot_cards and snapshot_cards.get("landmark"))
    criteria = role
    if observe_places:
        criteria = or_(role, and_(
            Image.image_type.in_(("location", "landmark")),
            Image.entity_key != "", func.substr(Image.entity_key, 1, 9) != "location_",
        ))
    # Read fresh scalars without refreshing ORM objects a caller may be editing.
    # Slot rows are authoritative even for old batch images that carry no
    # metadata. Resolve them in the same statement, scoped to this game.
    ready = ready_candidate_ids(game_id)
    images = (
        db.query(
            Image.image_id, Image.game_id, Image.image_type, *_card_scalars(sqlite),
            primary.label("is_primary"), (Image.image_id == selected).label("chosen"),
            raw.label("encoded"), Image.image_id.in_(ready).label("in_slot"),
        )
        .select_from(Image)
        .outerjoin(PortraitSelection, PortraitSelection.game_id == Image.game_id)
        .filter(Image.game_id == game_id, Image.is_active.is_(True), criteria)
        .order_by(priority.desc(), Image.created_at.desc(), Image.image_id.desc())
    )
    if observe_places:
        images = images.add_columns(role.label("eligible"))
    if entity_name is not None:
        images = images.filter(Image.entity_name == entity_name)

    seen = set()
    ambiguous = set()
    unmatched_places = set()
    for image in images:
        kind = "landmark" if image.image_type == "location" else str(image.image_type)
        key = image.entity_key or ""
        is_main = key in (b"player_main", "player_main")
        is_npc = key.startswith(b"npc_") if isinstance(key, bytes) else key.startswith("npc_")
        try:
            name = image.entity_name.decode("utf-8") if sqlite and image.entity_name else image.entity_name
        except UnicodeDecodeError:
            name = None
        if not name:
            # With no trustworthy key we cannot certify absence for unmatched
            # cards of this role. Exact identities elsewhere remain usable.
            if unknown_cards is not None and snapshot_cards is not None:
                roles: tuple[str, ...] = (kind,)
                if kind == "character" and not is_npc:
                    roles = ("player",) if is_main or image.in_slot else ("character", "player")
                unknown_cards.update((role, None) for role in roles if snapshot_cards.get(role))
            continue
        if (kind, name) in seen:
            continue
        card = "player" if kind == "character" and name == player_name else kind
        if snapshot_cards is not None and name not in snapshot_cards.get(card, ()):
            continue
        if observe_places and not image.eligible:
            unmatched_places.add((kind, name))
            continue
        usable, metadata = _card_metadata(image.encoded)
        # A legacy type can be wrong. A batch slot, selection or main key
        # cannot identify a prop or a landmark. Mark the winning row unusable
        # so neither the reader nor the scene can silently take its predecessor.
        candidate = image.in_slot or (
            isinstance(metadata, dict) and metadata.get("batch_id") is not None
        )
        if kind != "character":
            if is_main or candidate or image.chosen:
                usable = False
        else:
            if name == player_name:
                # Only a chosen or primary batch candidate belongs on the
                # player's card. Preserve legacy unkeyed art for either role.
                if is_npc:
                    continue
                # Old candidate batches may have missing or pre-player_main keys.
                if not image.chosen and not image.is_primary:
                    if candidate:
                        continue
                    if is_main and not usable:
                        # This could be either legacy art or an unselected candidate.
                        # Keep looking for a usable card before authorizing a new job.
                        ambiguous.add((kind, name))
                        continue
            elif is_main or candidate or image.chosen:
                continue
        # Establish ownership before reserving this slot. A broken selection
        # leaves it blank, never promoting an older image in its place.
        seen.add((kind, name))
        if not usable:
            if unknown_cards is not None:
                unknown_cards.add((card, name))
            if for_write:
                from src.services.image.ownership import ImageWriteConflict

                raise ImageWriteConflict()
            continue
        try:
            values = _card_values(image, sqlite)
        except ValueError as exc:
            # Nothing here catches SQL errors. An invalid active identity cannot
            # authorize a rewrite or give an older version its place.
            if unknown_cards is not None:
                unknown_cards.add((card, name))
            if for_write:
                from src.services.image.ownership import ImageWriteConflict

                raise ImageWriteConflict() from exc
            continue
        snapshot = Image(
            **values, image_id=image.image_id, game_id=image.game_id, image_type=image.image_type,
            is_primary=image.is_primary, metadata_json=metadata, is_active=True,
        )
        if kind == "character" and not (is_main or is_npc or image.chosen or candidate):
            previous_role = _observed_role(snapshot)
            if previous_role and previous_role != card:
                seen.discard((kind, name))
                continue
        if scope is not None and not scope.permits(card, snapshot):
            # An older selection stays intact on disk but cannot shadow the new card.
            seen.discard((kind, name))
            continue
        yield card, name, snapshot
    if unknown_cards is not None:
        unknown_cards.update(("player", name) for _, name in ambiguous - seen)
        unknown_cards.update(unmatched_places - seen)
    if for_write and ambiguous - seen:
        from src.services.image.ownership import ImageWriteConflict

        raise ImageWriteConflict()


def ready_candidate_ids(game_id: int) -> Any:
    return select(PortraitCandidateSlot.image_id).join(
        PortraitCandidateBatch, PortraitCandidateSlot.batch_id == PortraitCandidateBatch.batch_id
    ).where(
        PortraitCandidateBatch.game_id == game_id,
        PortraitCandidateSlot.status == "ready",
        PortraitCandidateSlot.image_id.isnot(None),
    )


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


def collection_cards(
    payload: dict[str, Any], *, include_shadowed: bool = False,
) -> dict[str, set[str]]:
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
        if not include_shadowed:
            cards["character"].discard(player)
        cards["player"] = {player}
    return cards


def origin_image_scope(previous: Optional[dict[str, Any]]) -> ColumnElement[bool]:
    """Limit an era change to the previous collection, not the whole gallery."""
    primary = and_(Image.image_type == "character", Image.entity_key == "player_main")
    if previous is None:
        return primary
    # An era change also retires the old art of a real companion who
    # temporarily shares the player's name. A rename alone does not.
    cards = collection_cards(previous, include_shadowed=True)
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


def _editable_cast_rows(
    db: Session, game_id: int, names: set[str],
) -> Iterator[tuple[Image, Image]]:
    """Match character cards without touching portraits or candidate batches."""
    selected = select(PortraitSelection.image_id).where(
        PortraitSelection.game_id == game_id, PortraitSelection.image_id.isnot(None),
    )
    rows = db.query(Image).filter(
        Image.game_id == game_id, Image.is_active.is_(True), image_role("character"),
        Image.entity_name.in_(names),
        or_(Image.entity_key.is_(None), Image.entity_key != "player_main"),
        Image.image_id.notin_(ready_candidate_ids(game_id)), Image.image_id.notin_(selected),
    )
    for row, card in locked_card_rows(db, rows):
        if card is None or (isinstance(card.metadata_json, dict) and card.metadata_json.get("batch_id") is not None):
            continue
        yield row, card


def _remember_legacy_roles(
    db: Session, game_id: int, before: dict[str, Any], new_player: set[str],
) -> None:
    """Pin only exact old card identities before the name changes meaning."""
    from src.database.collection_snapshot import decode_collection_images, encoded_collection_images
    from src.database.models import GameState
    from src.services.image.ownership import StoredImage

    cards = collection_cards(before)
    old_player = next(iter(cards["player"]), "")
    if not old_player:
        return
    at_risk = {"player": {old_player}, "character": cards["character"] & new_player}

    def identity(image: Image) -> tuple[int, str, str]:
        asset = StoredImage.capture(image)
        return asset.image_id, str(image.entity_name), asset.fingerprint()

    # First in a set does not mean player. The generic key written on a
    # redraw is just as ambiguous as a missing key.
    pending = {
        identity(card): (row, card)
        for row, card in _editable_cast_rows(db, game_id, at_risk["character"] | at_risk["player"])
        if not str(card.entity_key).startswith("npc_") and not _observed_role(card)
    }
    if not pending:
        return
    winners = {
        identity(image): role for role, _, image in visible_card_images(
            db, game_id, player_name=old_player, image_type="character",
            snapshot_cards=at_risk, branch=before.get("save_branch"),
        )
    }
    # An older row can surface after the winner is hidden or withdrawn.
    # Consult historical manifests only for those remaining ambiguous rows.
    history: dict[tuple[int, str, str], set[str]] = {key: set() for key in pending if key not in winners}
    if history:
        snapshots = db.query(encoded_collection_images(db)).filter(
            GameState.game_id == game_id, GameState.collection_images.isnot(None),
        )
        for (raw,) in snapshots.yield_per(128):
            for ref in decode_collection_images(raw) or ():
                key = (ref.image_id, ref.name, ref.fingerprint)
                if key in history and ref.kind in ("player", "character"):
                    history[key].add(ref.kind)
        winners.update({key: next(iter(kinds)) for key, kinds in history.items() if len(kinds) == 1})

    edits = []
    for key, (row, card) in pending.items():
        if key in winners:
            proof = _role_proof(winners[key], card)
            setattr(row, "metadata_json", {**(card.metadata_json or {}), _LEGACY_CARD: proof})
            edits.append(row)
    if edits:
        db.flush(edits)


def retire_removed_cast(
    db: Session, game_id: int, before: dict[str, Any], after: dict[str, Any],
) -> None:
    """A dropped pre-play relationship must not donate its portrait to a namesake."""
    from src.game.story_origin import is_unplayed_profile
    from src.services.image.collection_retirement import retire_card_rows

    if not is_unplayed_profile(before):
        return
    # A rename can temporarily hide an NPC. Compare actual memberships,
    # including family and independent cards, even while the player has that
    # name. Only settings-derived names are eligible for retirement here.
    declared = collection_cards({**before, "characters": {}}, include_shadowed=True)
    remaining = collection_cards(after, include_shadowed=True)
    if declared["player"] != remaining["player"]:
        _remember_legacy_roles(db, game_id, before, remaining["player"])
    removed = declared["character"] - remaining["character"]
    if not removed:
        return

    # Match the reader's NPC scope. Name alone never owns a portrait, a
    # candidate slot, or a prop. Keep files needed by older snapshots intact.
    db.query(CollectionImageJob).filter(
        CollectionImageJob.game_id == game_id, CollectionImageJob.entity_type == "character",
        CollectionImageJob.name.in_(removed), CollectionImageJob.active_key.isnot(None),
    ).update({"active_key": None, "status": "cancelled"}, synchronize_session=False)
    heroes = declared["player"] | remaining["player"]

    def removed_card_rows() -> Iterator[tuple[Image, Image]]:
        for row, card in _editable_cast_rows(db, game_id, removed):
            if not str(card.entity_key).startswith("npc_"):
                role = _observed_role(card)
                if role == "player" or (card.entity_name in heroes and role != "character"):
                    continue
            yield row, card

    retire_card_rows(db, game_id, removed_card_rows())


def cancel_named_image_jobs(db: Session, game_id: int, kind: str, name: str) -> None:
    db.query(CollectionImageJob).filter_by(
        game_id=game_id, entity_type=kind, name=name,
    ).filter(CollectionImageJob.active_key.isnot(None)).update(
        {"active_key": None, "status": "cancelled"}, synchronize_session=False
    )


def detach_collection_images(db: Session, game_id: int, kind: str, name: str) -> None:
    # A new entry can reuse the name immediately after commit, before file cleanup.
    from src.services.image.collection_retirement import retire_card_rows

    cancel_named_image_jobs(db, game_id, kind, name)
    rows = db.query(Image).filter(
        Image.game_id == game_id,
        image_role(kind),
        Image.entity_name == name,
        Image.is_active.is_(True),
    )
    retire_card_rows(db, game_id, locked_card_rows(db, rows))
