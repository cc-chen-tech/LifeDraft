"""Server-owned references to the collection visible at a saved story snapshot."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Optional, Union, cast

from sqlalchemy import LargeBinary, Text
from sqlalchemy import cast as sql_cast
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.database.models import GameState, Image, PortraitSelection

_CARD_KINDS = ("player", "character", "item", "landmark")


@dataclass(frozen=True)
class CollectionImageRef:
    kind: str
    name: str
    image_id: int
    fingerprint: str


def encoded_collection_images(db: Session) -> ColumnElement[Any]:
    """Keep optional media outside the ORM JSON decoder, even for damaged legacy bytes."""
    if db.get_bind().dialect.name == "sqlite":
        return sql_cast(GameState.collection_images, LargeBinary)
    return sql_cast(GameState.collection_images, Text)


def card_key(kind: str, name: str) -> str:
    """Record uncertainty without copying more names or unverified image IDs."""
    return hashlib.sha256(json.dumps([kind, name]).encode()).hexdigest()


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # A second images array must not turn a damaged snapshot into an instruction
    # to clear every card. Apply the same check to fields inside each reference.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous collection snapshot")
    return result


def _manifest(encoded: Optional[Union[bytes, str]]) -> Optional[dict[str, Any]]:
    if encoded is None:
        return None
    try:
        raw = json.loads(encoded, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def _contents(raw: Optional[dict[str, Any]]) -> tuple[Optional[tuple[CollectionImageRef, ...]], frozenset[str]]:
    refs = read_collection_images(raw)
    return refs, frozenset(raw.get("unknown", ())) if raw and refs is not None else frozenset()


def decode_collection_state(
    encoded: Optional[Union[bytes, str]],
) -> tuple[Optional[tuple[CollectionImageRef, ...]], frozenset[str]]:
    return _contents(_manifest(encoded))


def decode_collection_images(encoded: Optional[Union[bytes, str]]) -> Optional[tuple[CollectionImageRef, ...]]:
    """File retention needs only the verified image identities."""
    return decode_collection_state(encoded)[0]


def read_collection_images(raw: object) -> Optional[tuple[CollectionImageRef, ...]]:
    """None means unknown or unsupported. An empty tuple means no visible images."""
    if (
        not isinstance(raw, dict)
        or type(raw.get("version")) is not int
        or raw["version"] != 1
        or not isinstance(raw.get("images"), list)
    ):
        return None
    refs: dict[tuple[str, str], CollectionImageRef] = {}
    seen_ids: set[int] = set()
    for row in raw["images"]:
        if not isinstance(row, dict):
            return None
        kind, name = row.get("kind"), row.get("name")
        image_id, fingerprint = row.get("image_id"), row.get("fingerprint")
        if (
            kind not in _CARD_KINDS
            or not isinstance(name, str) or not name
            or type(image_id) is not int or not 1 <= image_id < 2**63
            or not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-f]{64}", fingerprint)
            or (kind, name) in refs or image_id in seen_ids
        ):
            return None
        seen_ids.add(image_id)
        refs[kind, name] = CollectionImageRef(kind, name, image_id, fingerprint)
    unknown = raw.get("unknown", [])
    if not isinstance(unknown, list) or any(
        not isinstance(key, str) or (key not in _CARD_KINDS and not re.fullmatch("[0-9a-f]{64}", key))
        for key in unknown
    ):
        return None
    if unknown:
        keys = set(unknown)
        if not refs or len(keys) != len(unknown) or any(card_key(*key) in keys for key in refs):
            return None
    return tuple(refs.values())


@dataclass(frozen=True)
class CardVisibility:
    images: Optional[tuple[CollectionImageRef, ...]]
    unknown_cards: frozenset[str]
    branch: Optional[str] = None
    restrict_display: bool = True
    # The current confirmed selection can keep one additional portrait
    # visible, but cannot add a second selection or another rewind target.
    gallery_source: Optional[CollectionImageRef] = None
    gallery: Optional[tuple[int, str]] = None
    gallery_selected: bool = False

    def knows(self, kind: str, name: str) -> bool:
        if self.images is None:
            return False
        if not self.unknown_cards:
            return True
        if kind in self.unknown_cards:
            return any(ref.kind == kind and ref.name == name for ref in self.images)
        return card_key(kind, name) not in self.unknown_cards

    def permits(self, kind: str, image: Image, *, for_gallery: bool = False) -> bool:
        """Only a saved identity or a publication under this branch lock can bind art."""
        from src.services.image.ownership import StoredImage

        asset = StoredImage.capture(image)
        ref = CollectionImageRef(kind, str(image.entity_name), asset.image_id, asset.fingerprint())
        if self.images is not None and ref in self.images:
            return True
        if (
            kind == "player" and self.gallery and self.gallery[0] == ref.image_id
            and self.branch and self.restrict_display and image.is_active
            and image.image_type == "character" and (not image.entity_key or image.entity_key == "player_main")
            and (for_gallery or self.gallery_selected) and self.knows("player", ref.name)
            and self.gallery[1] == _gallery_proof(self.branch, self.gallery_source, ref.name, ref.fingerprint)
        ):
            return True
        metadata = image.metadata_json
        return bool(
            self.branch and isinstance(metadata, dict)
            and metadata.get(_PUBLISHED) == _publication(self.branch, ref.name, ref.fingerprint)
        )


_RESTRICTED = "_collection_rewind"
_PUBLISHED = "_collection_publication"


def _publication(branch: str, name: str, fingerprint: str) -> str:
    return hashlib.sha256(json.dumps([branch, name, fingerprint]).encode()).hexdigest()


def _gallery_proof(
    branch: str, chosen: Optional[CollectionImageRef], name: str, fingerprint: str,
) -> str:
    # StoredImage fingerprints cover the row, not the displayed name.
    data = ["gallery", branch, asdict(chosen) if chosen else None, name, fingerprint]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def record_publication(image: Image, branch: Optional[str]) -> None:
    """Bind only the locked, successfully published version, never an in-flight candidate."""
    if branch:
        from src.services.image.ownership import StoredImage

        proof = _publication(branch, str(image.entity_name), StoredImage.capture(image).fingerprint())
        setattr(image, "metadata_json", {**(image.metadata_json or {}), _PUBLISHED: proof})


def branch_visibility(
    db: Session, game_id: int, branch: Optional[str] = None, *, for_snapshot: bool = False,
) -> Optional[CardVisibility]:
    """An explicit restore binds later reads and saves to that branch."""
    head = select(func.max(GameState.state_id)).where(GameState.game_id == game_id).scalar_subquery()
    # Keep legacy display rules, but only JSON true can confer additional
    # access. SQLite extracts true and the integer 1 as the same SQL value.
    confirmed = (
        func.json_type(GameState.state_json, "$." + _RESTRICTED) == "true"
        if db.get_bind().dialect.name == "sqlite"
        else GameState.state_json[_RESTRICTED]
    )
    row = db.query(
        GameState.state_json["save_branch"].as_string(), GameState.state_json[_RESTRICTED].as_boolean(),
        encoded_collection_images(db), confirmed,
    ).filter(GameState.state_id == head).first()
    if branch is not None and (not row or row[0] != branch):
        return CardVisibility(None, frozenset())
    if not row or not row[0] or (not row[1] and not for_snapshot):
        return None
    raw = _manifest(row[2])
    images, unknown = _contents(raw)
    # Old branches can still display their existing art. A missing or partial
    # record is not evidence that those versions belonged to that timeline.
    if not row[1] and images is not None and not unknown:
        return None
    source = gallery = None
    selected = False
    if images is not None and row[3] is True and isinstance(row[0], str):
        source = next((ref for ref in images if ref.kind == "player"), None)
        extra = raw.get("portrait_gallery") if raw else None
        if isinstance(extra, dict):
            key, proof = extra.get("image_id"), extra.get("proof")
            if type(key) is int and 0 < key < 2**63 and isinstance(proof, str) and len(proof) == 64:
                gallery = (key, proof)
                # A surviving primary flag cannot promote a gallery-only
                # portrait if the real selection was removed or retired.
                selected = db.query(PortraitSelection.image_id).filter(
                    PortraitSelection.game_id == game_id, PortraitSelection.image_id == key,
                    PortraitSelection.is_user_selected.is_(True),
                ).first() is not None
    return CardVisibility(
        images, unknown, row[0], restrict_display=bool(row[1]),
        gallery_source=source, gallery=gallery, gallery_selected=selected,
    )


def _carry_portrait(
    db: Session, game_id: int, scope: CardVisibility, name: str, chosen: Optional[CollectionImageRef],
) -> Optional[dict[str, Any]]:
    # One restored portrait can depend on the live manifest. New candidates
    # already have their own publication evidence and must not be re-granted.
    if not scope.branch or not scope.restrict_display or not name:
        return None
    if scope.gallery:
        key = scope.gallery[0]
    elif scope.gallery_source and scope.gallery_source.name == name and chosen is not None:
        key = scope.gallery_source.image_id
    else:
        return None
    if chosen is not None and key == chosen.image_id:
        return None

    from src.services.image.collection_keys import locked_card_rows
    from src.services.image.ownership import StoredImage

    rows = db.query(Image).filter(
        Image.game_id == game_id, Image.image_id == key, Image.image_type == "character",
        Image.is_active.is_(True), Image.entity_name == name,
    )
    entry = next(locked_card_rows(db, rows), None)
    image = entry[1] if entry else None
    if image is None or (image.entity_key and image.entity_key != "player_main"):
        return None
    if not scope.permits("player", image, for_gallery=True):
        return None
    identity = StoredImage.capture(image).fingerprint()
    metadata = image.metadata_json
    if isinstance(metadata, dict) and metadata.get(_PUBLISHED) == _publication(scope.branch, name, identity):
        return None
    return {"image_id": key, "proof": _gallery_proof(scope.branch, chosen, name, identity)}


def capture_collection_images(
    db: Session, game_id: int, payload: dict[str, Any], confirmed: Optional[CardVisibility] = None,
) -> Optional[dict[str, Any]]:
    """Capture only visible media authorized for the story being committed."""
    scope = confirmed
    if scope is not None and scope.images is None and not scope.branch:
        return None

    from src.services.image.collection_keys import collection_cards, visible_card_images

    if not payload.get("player_name"):
        from src.database.state_repository import snapshot_profile

        payload = snapshot_profile(db, game_id, payload)

    cards = collection_cards(payload)
    if not any(cards.values()):
        if scope is not None and (scope.images is None or scope.unknown_cards):
            return None
        return {"version": 1, "images": []}

    from src.services.image.ownership import StoredImage

    refs = []
    chosen = None
    unknown: set[tuple[str, Optional[str]]] = set()
    player_name = next(iter(cards.get("player", ())), "")
    for kind, name, image in visible_card_images(
        db, game_id, player_name=player_name, snapshot_cards=cards, unknown_cards=unknown,
        scope=scope if scope is not None and scope.restrict_display else None,
    ):
        # For a legacy reader, verify the actual winner after ranking. Filtering
        # earlier could certify a lower-ranked image the player never saw.
        if scope is not None and not scope.restrict_display and not scope.permits(kind, image):
            continue
        asset = StoredImage.capture(image)
        saved = CollectionImageRef(kind, name, asset.image_id, asset.fingerprint())
        refs.append(asdict(saved))
        if kind == "player":
            chosen = saved
    # Keep the v1 images array readable by earlier servers. SQL NULL remains
    # wholly unknown. Only a fully observed empty collection gets images=[].
    markers = {kind if name is None else card_key(kind, name) for kind, name in unknown}
    if scope is not None:
        markers.update(scope.unknown_cards if scope.images is not None else _CARD_KINDS)
        for ref in refs:
            markers.discard(card_key(ref["kind"], ref["name"]))
    if not refs and markers:
        return None
    result: dict[str, Any] = {"version": 1, "images": refs}
    if markers:
        result["unknown"] = sorted(markers)
    if scope is not None and player_name and (
        chosen is not None or ("player" not in markers and card_key("player", player_name) not in markers)
    ):
        gallery = _carry_portrait(db, game_id, scope, player_name, chosen)
        if gallery:
            result["portrait_gallery"] = gallery
    return result


def keeps_collection_access(
    db: Session, game_id: int, before: Optional[CardVisibility], captured: Optional[dict[str, Any]],
) -> bool:
    """A menu-only repair cannot withdraw an active gallery grant by saving a different portrait."""
    if before is None or before.images is None or not captured or captured.get("unknown"):
        return False
    refs = read_collection_images(captured)
    if refs is None:
        return False
    removed = {ref.image_id: ref.kind for ref in set(before.images).difference(refs)}
    if not removed:
        return True

    from src.services.image.collection_keys import locked_card_rows

    after = CardVisibility(refs, frozenset(), before.branch)
    rows = db.query(Image).filter(
        Image.game_id == game_id, Image.is_active.is_(True), Image.image_id.in_(removed.keys()),
    )
    for row, image in locked_card_rows(db, rows):
        kind = removed[cast(int, row.image_id)]
        if image is None or (before.permits(kind, image) and not after.permits(kind, image)):
            return False
    return True


def new_game_state(
    db: Session, *, game_id: int, week: int, age: int, state_json: dict[str, Any],
    is_save_point: bool = False, save_name: Optional[str] = None, confirmed: Optional[CardVisibility] = None,
) -> GameState:
    """Call after merging story changes, within the same game lock and transaction."""
    scope = confirmed
    if scope is None and state_json.get("save_branch"):
        scope = branch_visibility(db, game_id, state_json["save_branch"], for_snapshot=True)
    if scope is not None and scope.restrict_display:
        # A complete inventory can follow a legacy rewind. A still-active row
        # absent from both inventories does not belong to the new branch.
        # Keep this boundary in storage, outside player state and prompts.
        state_json = {**state_json, _RESTRICTED: True}
    return GameState(
        game_id=game_id, week=week, age=age, state_json=state_json,
        is_save_point=is_save_point, save_name=save_name,
        collection_images=capture_collection_images(db, game_id, state_json, scope),
    )
