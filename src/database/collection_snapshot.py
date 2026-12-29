"""Server-owned references to the collection visible at a saved story snapshot."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Optional, Union

from sqlalchemy import LargeBinary, Text
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.database.models import GameState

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


def decode_collection_state(
    encoded: Optional[Union[bytes, str]],
) -> tuple[Optional[tuple[CollectionImageRef, ...]], frozenset[str]]:
    if encoded is not None:
        try:
            raw = json.loads(encoded, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return None, frozenset()
        refs = read_collection_images(raw)
        if refs is not None:
            return refs, frozenset(raw.get("unknown", ()))
    return None, frozenset()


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


def capture_collection_images(
    db: Session, game_id: int, payload: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """Capture a locked game's visible image identities without loading files or URLs."""
    # Until restore switches active images in this same transaction, even a
    # subsequent save on the restored branch may still see a future image.
    if payload.get("save_branch"):
        return None

    from src.services.image.collection_keys import collection_cards, visible_card_images

    if not payload.get("player_name"):
        from src.database.state_repository import snapshot_profile

        payload = snapshot_profile(db, game_id, payload)

    cards = collection_cards(payload)
    if not any(cards.values()):
        return {"version": 1, "images": []}

    from src.services.image.ownership import StoredImage

    refs = []
    unknown: set[tuple[str, Optional[str]]] = set()
    player_name = next(iter(cards.get("player", ())), "")
    for kind, name, image in visible_card_images(
        db, game_id, player_name=player_name, snapshot_cards=cards, unknown_cards=unknown
    ):
        asset = StoredImage.capture(image)
        refs.append(asdict(CollectionImageRef(kind, name, asset.image_id, asset.fingerprint())))
    # Keep the v1 images array readable by earlier servers. SQL NULL remains
    # wholly unknown. Only a fully observed empty collection gets images=[].
    if not refs and unknown:
        return None
    result: dict[str, Any] = {"version": 1, "images": refs}
    if unknown:
        result["unknown"] = sorted(kind if name is None else card_key(kind, name) for kind, name in unknown)
    return result


def new_game_state(
    db: Session, *, game_id: int, week: int, age: int, state_json: dict[str, Any],
    is_save_point: bool = False, save_name: Optional[str] = None,
) -> GameState:
    """Call after merging story changes, within the same game lock and transaction."""
    return GameState(
        game_id=game_id, week=week, age=age, state_json=state_json,
        is_save_point=is_save_point, save_name=save_name,
        collection_images=capture_collection_images(db, game_id, state_json),
    )
