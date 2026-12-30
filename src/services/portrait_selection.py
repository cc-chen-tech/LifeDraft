"""Read and initialize a game's persisted protagonist portrait selection."""

import json
from datetime import datetime
from typing import Optional, cast

from sqlalchemy import LargeBinary, Text, or_
from sqlalchemy import cast as sql_cast
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session
from sqlalchemy.sql.elements import ColumnElement

from src.database.collection_snapshot import CardVisibility, branch_visibility
from src.database.models import (Game, Image, PortraitCandidateBatch, PortraitCandidateSlot,
                                 PortraitImageGenerationJob, PortraitSelection)
from src.services.image_storage import ImageStorageError, ImageStorageService


def _selected_portrait_query(db: Session, game_id: int) -> Query[Image]:
    # A rewind can replace the selection and retire its old image in one commit.
    # Read both together so a non-primary choice cannot disappear between reads.
    selected: ColumnElement[bool] = PortraitSelection.image_id.isnot(None)
    if not db.autoflush:
        # Respect an in-flight selection without flushing unrelated changes.
        for choice in db.dirty:
            if isinstance(choice, PortraitSelection) and choice.game_id == game_id:
                selected = Image.image_id == choice.image_id
                break
    return (
        db.query(Image)
        .outerjoin(
            PortraitSelection,
            (PortraitSelection.game_id == Image.game_id)
            & (PortraitSelection.image_id == Image.image_id),
        )
        .filter(
            Image.game_id == game_id,
            Image.image_type == "character",
            Image.entity_key == "player_main",
            Image.is_active.is_(True),
            or_(selected, Image.is_primary.is_(True)),
        )
        .order_by(selected.desc(), Image.created_at.desc(), Image.image_id.desc())
    )


def _allowed_portrait_id(db: Session, game_id: int, image_id: int, *, for_gallery: bool = False) -> bool:
    scope = branch_visibility(db, game_id)
    if scope is None:
        return True
    from src.services.image.collection_keys import card_identity, card_query

    row = card_query(db, db.query(Image).filter_by(
        game_id=game_id, image_id=image_id, is_active=True, image_type="character", entity_key="player_main",
    )).first()
    image = card_identity(db, row) if row is not None else None
    return image is not None and scope.permits("player", image, for_gallery=for_gallery)


def selected_portrait(db: Session, game_id: int) -> Optional[Image]:
    query = _selected_portrait_query(db, game_id)
    scope = branch_visibility(db, game_id)
    if scope is None:
        return query.first()
    from src.services.image.collection_keys import card_identity, card_query

    row = card_query(db, query).first()
    if row is None:
        return None
    identity = card_identity(db, row)
    if identity is None or not scope.permits("player", identity):
        return None
    return cast(Image, row[0])


def scene_reference_scope(db: Session, game_id: int) -> Optional[CardVisibility]:
    # A legacy save may display unverified art. Passing it to a model needs
    # the same branch evidence as recording it in a new snapshot.
    return branch_visibility(db, game_id, for_snapshot=True)


def scene_portrait(db: Session, game_id: int, requested_id: Optional[int] = None) -> Optional[Image]:
    """The live selection outranks a client ID captured before a rewind or a new choice."""
    from src.services.image.collection_keys import card_identity, card_query, ready_candidate_ids

    row = card_query(db, _selected_portrait_query(db, game_id)).first()
    legacy = row is None
    # Older saves can have an explicit single portrait with no primary flag
    # or selection. A batch candidate is never such a legacy portrait.
    if legacy and requested_id:
        single = db.query(Image).filter(
            Image.game_id == game_id, Image.image_id == requested_id, Image.is_active.is_(True),
            Image.image_type == "character", Image.entity_key == "player_main",
            ~Image.image_id.in_(ready_candidate_ids(game_id)),
        )
        row = card_query(db, single).first()
    if row is None:
        return None
    # Treat damaged optional media as unavailable without hiding database errors
    # or borrowing the next portrait in the ranking.
    image = card_identity(db, row)
    if image is None:
        return None
    metadata = image.metadata_json
    if legacy and isinstance(metadata, dict) and metadata.get("batch_id") is not None:
        return None
    scope = scene_reference_scope(db, game_id)
    return image if scope is None or scope.permits("player", image) else None


def selected_portrait_id(db: Session, game_id: int) -> Optional[int]:
    # A receipt needs no image payload, which may contain damaged legacy JSON.
    query = _selected_portrait_query(db, game_id)
    value = query.with_entities(Image.image_id).limit(1).scalar()
    if value is None or not _allowed_portrait_id(db, game_id, value):
        return None
    return int(value)


def rewound_character_gallery(db: Session, game_id: int) -> Optional[list[Image]]:
    """Annotate only detached responses. Display alone never grants selection or reference use."""
    from src.database.state_repository import latest_snapshot_branch
    from src.services.collection_image_jobs import saved_player_name
    from src.services.image.collection_keys import card_identity, card_query

    branch = latest_snapshot_branch(db, game_id)
    if not branch or branch == "original":
        return None
    scope = branch_visibility(db, game_id, branch)
    player = saved_player_name(db, game_id)
    rows = db.query(Image).filter_by(game_id=game_id, image_type="character", is_active=True)
    result = []
    candidates = []
    display_only = set()
    for row in card_query(db, rows).add_columns(Image.prompt_text):
        image = card_identity(db, row)
        if image is None:
            continue
        if not image.entity_key and image.entity_name != player:
            # A legacy NPC stays in the gallery, with its role identified only
            # on this detached response. Never rewrite a stored key.
            setattr(image, "entity_key", f"npc_{image.entity_name}")
        elif not image.entity_key or image.entity_key == "player_main":
            if scope is not None and not scope.permits("player", image):
                if not scope.permits("player", image, for_gallery=True):
                    continue
                display_only.add(image.image_id)
            if not image.entity_key:
                # An unkeyed portrait can never satisfy a selection request,
                # even before the first save on this branch.
                setattr(image, "entity_key", "player_gallery_view_only")
            else:
                candidates.append(image)
        setattr(image, "prompt_text", row.prompt_text)
        result.append(image)
    if candidates:
        current = selected_portrait_id(db, game_id)
        others = [image for image in candidates if image.image_id != current]
        selectable = _selectable_ids(db, game_id, others, current)
        for image in others:
            if image.image_id not in selectable:
                setattr(image, "entity_key", "player_gallery_view_only")
            elif image.image_id in display_only:
                setattr(image, "entity_key", "player_gallery")
    return result


def set_default_portrait(db: Session, game_id: int, image_id: int) -> None:
    from src.services.portrait_candidate_jobs import _lock_game

    # Serialize with manual selection and feedback completion. Refresh after the
    # lock so a stale session cannot replace a newly committed valid choice.
    _lock_game(db, game_id)
    row = db.get(PortraitSelection, game_id, populate_existing=True)
    if row is not None:
        current = db.query(Image.image_id).filter_by(
            image_id=row.image_id, game_id=game_id, image_type="character",
            entity_key="player_main", is_active=True,
        ).scalar()
        if current is not None and _allowed_portrait_id(db, game_id, current):
            return
        row.image_id, row.is_user_selected = image_id, False
        db.flush()
        return

    try:
        with db.begin_nested():
            db.add(PortraitSelection(game_id=game_id, image_id=image_id, is_user_selected=False))
            db.flush()
    except IntegrityError:
        # Another transaction may have selected a portrait since the empty read.
        # Roll back only the insert, leaving the caller's image and slot writes intact.
        if db.get(PortraitSelection, game_id) is None:
            raise


def _selectable_ids(
    db: Session, game_id: int, portraits: list[Image], current: Optional[int],
) -> set[int]:
    """Check visible, active player portraits together. PUT repeats this under lock."""
    if not portraits:
        return set()
    ids = {image.image_id for image in portraits}
    if current is not None:
        ids.add(current)
    occupied = set()
    ready: dict[int, set[int]] = {}
    slot = PortraitCandidateSlot
    for image_id, batch_id, status in db.query(slot.image_id, slot.batch_id, slot.status).filter(
        slot.image_id.in_(ids),
    ):
        occupied.add(image_id)
        if status == "ready":
            ready.setdefault(batch_id, set()).add(image_id)

    # A missing or superseded batch must never turn a candidate into a legacy single.
    allowed = {
        int(image.image_id) for image in portraits
        if image.image_id not in occupied and not (image.metadata_json or {}).get("batch_id")
    }
    if not any(image.image_id in occupied for image in portraits):
        return allowed

    from src.services.portrait_image_jobs import _matches_portrait_source, _portrait_source

    game = db.query(Game.user_id, Game.created_at).filter_by(game_id=game_id).first()
    if game is None:
        return allowed
    source = _portrait_source(db, game_id)
    job = PortraitImageGenerationJob
    batch = PortraitCandidateBatch
    sqlite = db.get_bind().dialect.name == "sqlite"
    # Decode per job. One malformed SQLite value must not make the gallery
    # unreadable or cause a previous batch to become the newest by omission.
    rows = (
        db.query(
            batch.batch_id, job.user_id,
            sql_cast(job.request_json, LargeBinary) if sqlite else sql_cast(job.request_json, Text),
            sql_cast(job.created_at, LargeBinary) if sqlite else job.created_at,
        )
        .outerjoin(job, (job.job_id == batch.job_id) & (job.game_id == batch.game_id))
        .filter(batch.game_id == game_id)
        .order_by(batch.batch_id.desc())
    )
    newest = True
    # Only a request for the selection itself may use a restored older branch.
    selected_slot = len(portraits) == 1 and current == portraits[0].image_id
    for batch_id, owner, encoded, timestamp in rows:
        try:
            request = json.loads(encoded)
            created = datetime.fromisoformat(timestamp.decode()) if sqlite else timestamp
            if not isinstance(request, dict) or not isinstance(created, datetime):
                break
            if game.user_id is not None and game.user_id != owner:
                continue
            if game.created_at and game.created_at > created:
                continue
        except (AttributeError, ValueError, TypeError, RecursionError):
            break
        if not _matches_portrait_source(request, source, selected_slot=selected_slot):
            continue
        candidates = ready.get(batch_id, set())
        if newest:
            allowed.update(candidates)
            newest = False
        if current is None or current in candidates:
            allowed.update(candidates)
            break
    return allowed


def is_selectable_candidate(db: Session, game_id: int, image_id: int) -> bool:
    if not _allowed_portrait_id(db, game_id, image_id, for_gallery=True):
        return False
    image = db.get(Image, image_id)
    if (image is None or image.game_id != game_id or image.image_type != "character"
            or image.entity_key != "player_main" or not image.is_active):
        return False
    return image_id in _selectable_ids(db, game_id, [image], selected_portrait_id(db, game_id))


def select_portrait(db: Session, game_id: int, image_id: int) -> Image:
    image = db.get(Image, image_id)
    if (image is None or image.game_id != game_id or image.image_type != "character"
            or image.entity_key != "player_main"):
        raise ValueError("图片不属于当前主角")
    if not image.is_active or not is_selectable_candidate(db, game_id, image_id):
        raise ValueError("图片不可选择")
    try:
        if not ImageStorageService(storage_type=image.storage_type).get_image_data(
            image.storage_path, image.storage_type
        ):
            raise ValueError("图片文件不可用")
    except (ImageStorageError, OSError) as exc:
        raise ValueError("图片文件不可用") from exc
    # Storage may involve remote IO. Only lock after it returns, then repeat
    # eligibility checks against fresh database state before saving the choice.
    from src.services.portrait_candidate_jobs import _lock_game

    try:
        _lock_game(db, game_id)
        db.expire_all()
        image = db.get(Image, image_id)
        if (image is None or image.game_id != game_id or image.image_type != "character"
                or image.entity_key != "player_main"):
            raise ValueError("图片不属于当前主角")
        if not image.is_active or not is_selectable_candidate(db, game_id, image_id):
            raise ValueError("图片不可选择")
        row = db.get(PortraitSelection, game_id)
        if row is None:
            db.add(PortraitSelection(game_id=game_id, image_id=image_id, is_user_selected=True))
        else:
            row.image_id, row.is_user_selected = image_id, True
        db.commit()
        return image
    except Exception:
        db.rollback()
        raise
