"""Restore only the exact, authorized collection media of a confirmed save point."""

from __future__ import annotations

import hashlib
import io
from typing import Any, Optional, cast

from PIL import Image as PillowImage
from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.database.collection_snapshot import CardVisibility
from src.database.models import (
    Game, Image, PortraitCandidateBatch, PortraitCandidateSlot, PortraitSelection, SessionLocal,
)
from src.database.save_point_repository import SavePointSource
from src.database.state_repository import snapshot_profile
from src.services.image.collection_keys import (
    card_identity, card_query, collection_cards, image_role, ready_candidate_ids,
)
from src.services.image.ownership import StoredImage
from src.services.image.reference_source import read_reference
from src.services.image.scene_source import saved_scene_state
from src.services.image_storage import ImageStorageError, ImageStorageService


# Cover the complete H3 generation range without allocating an unbounded
# pixel buffer for legacy files. Normal local JPEGs are at most 1024px wide.
_MAX_RESTORE_PIXELS = 20_000_000


def _published_bytes(
    db: Session, image: Image, storage: ImageStorageService, *, preflight: bool = False,
) -> bytes:
    # Use the same reader and owner checks as published art. A saved reference
    # to a scene, another user's directory or an abandoned root is not proof.
    asset = StoredImage.capture(image)
    if asset.storage_type not in ("local", "oss"):
        return b""
    path = (
        storage._local_url_path(asset.storage_path) if asset.storage_type == "local"
        else storage.deletion_key(asset.storage_path, "oss") or ""
    )
    if path.split("/")[1:2] == ["round_scene"]:
        return b""
    try:
        # An old NULL storage type represents local media, even on OSS hosts.
        if not image.storage_type and storage.storage_type != "local":
            storage = ImageStorageService(storage_type="local")
        return read_reference(db, storage, image, release_connection=preflight)
    except (OSError, ValueError, ImageStorageError):
        return b""


def _decodable(data: bytes) -> bool:
    try:
        stream = io.BytesIO(data)
        with PillowImage.open(stream) as picture:
            if picture.width * picture.height > _MAX_RESTORE_PIXELS:
                return False
            # verify catches PNG checksum damage, but not a truncated JPEG
            # scan or damaged pixel data in a correctly checksummed PNG.
            picture.verify()
        with PillowImage.open(stream) as picture:
            picture.load()
        return True
    except (OSError, ValueError, SyntaxError, EOFError, PillowImage.DecompressionBombError):
        return False


def check_restore_images(source: SavePointSource) -> dict[str, bytes]:
    """Decode once per distinct file before taking the game lock. Keep only digests."""
    refs = {ref.image_id: ref for ref in source.images or ()}
    with SessionLocal() as db:
        rows = db.query(Image).join(Game, Game.game_id == Image.game_id).filter(
            Game.user_id == source.user_id, Image.game_id == source.game_id, Image.image_id.in_(refs),
            or_(image_role("character"), image_role("item"), image_role("landmark")),
        )
        candidates = [card_identity(db, row) for row in card_query(db, rows)]
        db.close()
        storage = ImageStorageService()
        verified: dict[str, bytes] = {}
        decoded: dict[bytes, bool] = {}
        for image in candidates:
            if image is None:
                continue
            asset = StoredImage.capture(image)
            ref = refs[asset.image_id]
            if asset.fingerprint() != ref.fingerprint or image.entity_name != ref.name:
                continue
            data = _published_bytes(db, image, storage, preflight=True)
            if not data:
                continue
            digest = hashlib.sha256(data).digest()
            if digest not in decoded:
                decoded[digest] = _decodable(data)
            if decoded[digest]:
                verified[ref.fingerprint] = digest
            del data
        return verified


def _restore_selection(db: Session, source: SavePointSource, portrait: Optional[Image]) -> None:
    selected = db.get(PortraitSelection, source.game_id, populate_existing=True, with_for_update=True)
    if selected is not None and (portrait is None or selected.image_id != portrait.image_id):
        # Replacing a corrupt portrait link must not turn the same bytes
        # into ordinary gallery art. Card roles are restored from their
        # manifest below the game lock. Only this separate location lacks
        # that evidence. Preserve its file and every other gallery row.
        db.query(Image).filter(
            Image.game_id == source.game_id, Image.image_id == selected.image_id,
            Image.image_type == "location",
            or_(image_role("location"), Image.entity_key.startswith("location_", autoescape=True)),
        ).update({Image.is_active: False}, synchronize_session="fetch")
    if portrait is None:
        if selected is not None:
            db.delete(selected)
        return
    if selected is None:
        db.add(PortraitSelection(game_id=source.game_id, image_id=portrait.image_id))
    else:
        selected.image_id = portrait.image_id

    # A redraw can replace the ready image in its original candidate slot.
    # Only reverse that link for the selected portrait in the same owned batch.
    metadata = portrait.metadata_json
    if not isinstance(metadata, dict):
        return
    batch_id, index = metadata.get("batch_id"), metadata.get("slot_index")
    if type(batch_id) is not int or type(index) is not int:
        return
    slot = (
        db.query(PortraitCandidateSlot)
        .join(PortraitCandidateBatch, PortraitCandidateBatch.batch_id == PortraitCandidateSlot.batch_id)
        .filter(
            PortraitCandidateBatch.game_id == source.game_id, PortraitCandidateBatch.user_id == source.user_id,
            PortraitCandidateSlot.batch_id == batch_id, PortraitCandidateSlot.slot_index == index,
            PortraitCandidateSlot.status == "ready",
        )
        .with_for_update().one_or_none()
    )
    if slot is not None:
        slot.image_id = portrait.image_id


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return value if isinstance(value, str) else ""


def restore_collection_images(
    db: Session, source: SavePointSource, payload: dict[str, Any], verified: dict[str, bytes]
) -> CardVisibility:
    """Under the game lock, switch only known cards on the old or restored branch."""
    if source.images is None:
        return CardVisibility(None, frozenset())
    game = source.game_id
    cards = collection_cards(snapshot_profile(db, game, payload))
    previous = collection_cards(snapshot_profile(db, game, saved_scene_state(db, game)))
    affected = {kind: names | previous[kind] for kind, names in cards.items()}
    player = next(iter(cards["player"]), "")
    switch_player = bool(player and source.knows_collection_card("player", player))
    refs = {ref.image_id: ref for ref in source.images}
    query = db.query(Image).filter(
        Image.game_id == game,
        or_(image_role("character"), image_role("item"), image_role("landmark")),
        or_(Image.is_active.is_(True), Image.image_id.in_(refs)),
    )
    rows = card_query(db, query).add_columns(
        Image.image_id.in_(ready_candidate_ids(game)).label("in_slot"),
    ).with_for_update()
    storage = ImageStorageService()
    portrait = None
    for row in rows:
        target = row[0]
        name, key = _text(row.entity_name), _text(row.entity_key)
        kind = "landmark" if row.image_type == "location" else str(row.image_type)
        image = card_identity(db, row)
        metadata = image.metadata_json if image is not None else None
        candidate = row.in_slot or (isinstance(metadata, dict) and metadata.get("batch_id") is not None)
        if kind == "character" and (
            key == "player_main" or candidate
            or (name in affected["player"] and name not in cards["character"] and not key.startswith("npc_"))
        ):
            kind = "player"
        if kind == "player":
            if not switch_player:
                continue
        elif name not in affected[kind] or not source.knows_collection_card(kind, name):
            continue
        ref = refs.get(cast(int, target.image_id))
        target.is_active = bool(
            image is not None and ref is not None and name in cards[kind]
            and ref.kind == kind and ref.name == name
            and StoredImage.capture(image).fingerprint() == ref.fingerprint
            and ref.fingerprint in verified
            # Recheck local ownership and bytes under the lock, without another
            # decode. Remote files are never fetched in the write transaction.
            and (
                image.storage_type == "oss"
                or hashlib.sha256(_published_bytes(db, image, storage)).digest() == verified[ref.fingerprint]
            )
        )
        if target.is_active:
            if kind == "player" and (key == "player_main" or candidate):
                portrait = image
            if isinstance(metadata, dict) and "_collection_retired" in metadata:
                setattr(target, "metadata_json", {k: v for k, v in metadata.items() if k != "_collection_retired"})
    if switch_player:
        _restore_selection(db, source, portrait)
    db.flush()
    # A missing name cannot establish whose selection should change. Preserve
    # it physically without granting the new story a portrait by default.
    unknown = source.unknown_cards if player else source.unknown_cards | {"player"}
    return CardVisibility(source.images, unknown)
