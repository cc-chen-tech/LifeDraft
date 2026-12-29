"""Short HTTP receipts for collection images. Only the worker calls the provider."""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config.prompts._helpers import scene_era_label
from src.api.schemas import CollectionImageStatus
from src.api.session_store import GameLoopSession, session_store
from src.database.collection_snapshot import branch_visibility, record_publication
from src.database.models import CollectionImageJob as Job, GameState
from src.database.models import (
    Game, Image, PortraitCandidateBatch, PortraitCandidateSlot, PortraitSelection, SessionLocal,
)
from src.database.state_repository import with_saved_profile
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.observability.request_context import bind_current_context
from src.services.collection_service import (
    CollectionService,
    EntityNotFoundError,
    PermissionDeniedError,
)
from src.services.image import ImageContentError, ImageProviderServiceError
from src.services.image.collection_keys import LANDMARK_PREFIX, visible_card_images
from src.services.image.collection_retirement import retire_collection_images
from src.services.image.ownership import (
    ImageWriteConflict,
    ImageWriteOrigin,
    StoredImage,
    lock_image_game,
)
from src.services.image.scene_source import saved_scene_state
from src.services.image_service import get_image_thread_pool
from src.utils.legacy_data import strip_retired_wealth_keys

logger = logging.getLogger(__name__)


def _story_scope(branch: Optional[str], settings: Any) -> str:
    # A rewind changes the branch, a draft rebase only the revision. Older
    # saves acquire revision 1 when first normalized.
    origin = settings.get("story_origin") if isinstance(settings, dict) else None
    revision = origin.get("revision") if isinstance(origin, dict) else None
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = 1
    return json.dumps([branch, revision]) + ":"


def _scope(state: PlayerState) -> str:
    return _story_scope(state.save_branch, state.character_settings)


def _same_story(saved: dict[str, Any], state: PlayerState) -> bool:
    return _story_scope(saved.get("save_branch"), saved.get("character_settings")) == _scope(state)


@dataclass(frozen=True)
class ImageCommand:
    game_id: int
    user_id: int
    kind: str
    name: str
    feedback: Optional[str] = None
    image_id: Optional[int] = None
    image_fingerprint: Optional[str] = None

    def active_key(self, state: PlayerState) -> str:
        return f"{_scope(state)}{self.game_id}:{self.kind}:{self.name}"

    def digest(self, state: PlayerState) -> str:
        fields = [self.active_key(state), self.user_id, self.feedback, self.image_id]
        # Preserve the digest of requests sent before cards carried a version.
        if self.image_fingerprint is not None:
            fields.append(self.image_fingerprint)
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def accepts_candidate(self, image: StoredImage) -> bool:
        # A newly rendered candidate must have the new key, never a legacy alias.
        if self.kind == "landmark":
            return (
                image.image_type == "location"
                and image.entity_key == LANDMARK_PREFIX + self.name
            )
        return image.image_type == self.kind

    def render(
        self,
        service: CollectionService,
        state: PlayerState,
        origin: Optional[ImageWriteOrigin],
    ) -> StoredImage:
        if self.kind == "character":
            if self.feedback is None:
                result = service.generate_character_image(self.game_id, self.name, state)
            else:
                service.validate_character_for_regenerate(self.name, state)
                result = service.regenerate_character_image(
                    self.game_id,
                    self.name,
                    self.feedback,
                    origin.image.image_id if origin else self.image_id,
                    player_state=state,
                    expected_origin=origin,
                )
        elif self.kind == "landmark":
            result = service.generate_landmark_image(self.game_id, self.name, state)
        elif self.feedback is not None:
            result = service.regenerate_item_image(
                self.game_id, self.name, self.feedback, state, expected_origin=origin
            )
        else:
            result = service.generate_item_image(self.game_id, self.name, state)
        if result is None:
            raise ValueError("未生成图片")
        if not isinstance(result, StoredImage) or not self.accepts_candidate(result):
            raise ImageWriteConflict()
        return result

    def snapshot(self, state: PlayerState) -> PlayerState:
        # A render must never mutate the live session or save an old chapter over a new one.
        def selected(group: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            return {self.name: deepcopy(group[self.name])} if self.name in group else {}

        return PlayerState.model_construct(
            player_name=state.player_name,
            save_branch=state.save_branch,
            character_settings=deepcopy(state.character_settings),
            characters=selected(state.characters),
            items=selected(state.items),
            landmarks=selected(state.landmarks),
        )


@dataclass(frozen=True)
class _RenderSource:
    """Only the requested entry and its rendering context must still match."""

    session: GameLoopSession
    loop: GameLoop
    state: PlayerState
    entry: Any
    owner_id: Optional[int]
    created_at: Optional[datetime]

    def matches(self, command: ImageCommand, current: dict[str, Any]) -> bool:
        if not _same_story(current, self.state):
            return False
        field = command.kind + "s"
        # A missed image cleanup cannot authorize an entry removed from the save.
        if command.name in (current.get("collection_exclusions") or {}).get(field, []):
            return False
        entries = current.get(field, {})
        if not isinstance(entries, dict):
            return False
        entry = strip_retired_wealth_keys(entries.get(command.name))
        if entry != getattr(self.state, field).get(command.name):
            return False
        profile = current.get("character_settings", {})
        if not isinstance(profile, dict):
            return False
        if command.kind != "character":
            return scene_era_label(profile) == scene_era_label(self.state.character_settings)
        return (
            current.get("player_name", "") == self.state.player_name
            and PlayerState.normalize_legacy_cast(strip_retired_wealth_keys(profile))
            == self.state.character_settings
        )

    def attached(self, command: ImageCommand) -> bool:
        live = self.loop.get_state()
        return (
            not self.session.retired
            and self.session.preview is None
            and self.session.game_loop is self.loop
            and self.session.game_id == command.game_id
            and self.session.user_id == command.user_id
            and live is not None
            and getattr(live, command.kind + "s").get(command.name) is self.entry
            and self.matches(command, vars(live))
        )

    def persisted(self, db: Session, command: ImageCommand) -> bool:
        game = db.get(Game, command.game_id)
        if game is None or game.user_id != self.owner_id or game.created_at != self.created_at:
            return False
        saved = saved_scene_state(db, command.game_id)
        if command.kind == "character" and saved:
            # Old snapshots may rely on the initial profile and derive the
            # entire cast at load. Never fill a hole in a populated cast or
            # substitute data from the requesting session.
            saved = with_saved_profile(saved, game.initial_state)
            if not saved.get("characters") and saved.get("character_settings"):
                restored = PlayerState.from_dict(saved)
                restored.initialize_characters_from_settings()
                saved = {**saved, "characters": restored.characters}
        return self.matches(command, saved)


@dataclass(frozen=True)
class Submission:
    job_id: str
    completion: Optional[Future[Optional[Exception]]] = None


def _expire(db: Session, game_id: int) -> None:
    # A killed worker cannot acknowledge its receipt. Never replay a possibly paid request.
    cutoff = datetime.utcnow() - timedelta(minutes=15)
    expired = db.query(Job).filter(
        Job.game_id == game_id, Job.active_key.isnot(None), Job.updated_at < cutoff
    )
    if expired.first():
        expired.update(
            {
                "active_key": None,
                "status": "failed",
                "error_code": "interrupted",
                "error_message": "图片生成中断，请重新生成。",
            },
            synchronize_session=False,
        )
        db.commit()


def _belongs_to_scope(job: Job, scope: str) -> bool:
    if job.source_scope is not None and job.source_scope != scope:
        return False
    if job.active_key is not None:
        # Pre-upgrade jobs still in flight have the full source in the
        # active key. Require the complete key, including the entity.
        return job.active_key == f"{scope}{job.game_id}:{job.entity_type}:{job.name}"
    return (job.source_scope or _story_scope(None, None)) == scope


def pending_images(
    db: Session, game_id: int, user_id: int, state: PlayerState
) -> list[CollectionImageStatus]:
    _expire(db, game_id)
    rows = (
        db.query(Job).filter_by(game_id=game_id, user_id=user_id).filter(Job.active_key.isnot(None))
    )
    prefix = _scope(state)
    return [
        CollectionImageStatus.model_validate(row, from_attributes=True)
        for row in rows
        if _belongs_to_scope(row, prefix)
    ]


def _saved_scope(db: Session, game_id: int, source_branch: str) -> str:
    # Polling must also work across workers. Project the two source fields
    # instead of loading a full story every two seconds.
    # SQLite may otherwise extract JSON from every old snapshot before
    # ORDER BY/LIMIT, including damaged saves that are no longer current.
    state = GameState.state_json
    head = select(func.max(GameState.state_id)).where(GameState.game_id == game_id).scalar_subquery()
    row = (
        db.query(state["save_branch"].as_string(), state["character_settings"]["story_origin"])
        .filter(GameState.state_id == head)
        .first()
    )
    if row is None:
        initial = Game.initial_state
        row = db.query(
            initial["save_branch"].as_string(), initial["character_settings"]["story_origin"]
        ).filter(Game.game_id == game_id).first()
    if row is None:
        raise EntityNotFoundError("游戏不存在")
    # A restore can commit between admission and a read on another connection.
    if (row[0] or "original") != source_branch:
        raise ImageWriteConflict()
    return _story_scope(row[0], {"story_origin": row[1]})


def saved_player_name(db: Session, game_id: int) -> str:
    """Resolve the player for receipts and legacy character list rows."""
    state, initial = GameState.state_json, Game.initial_state
    head = select(func.max(GameState.state_id)).where(GameState.game_id == game_id).correlate(None)
    row = (
        db.query(
            state["player_name"].as_string(), initial["player_name"].as_string(),
            state["character_settings"]["player_name"].as_string(),
            initial["character_settings"]["player_name"].as_string(), GameState.state_id,
        )
        .select_from(Game)
        .outerjoin(GameState, GameState.state_id == head.scalar_subquery())
        .filter(Game.game_id == game_id)
        .first()
    )
    if row is None:
        raise EntityNotFoundError("游戏不存在")
    return str(row[0] or row[1] or (row[2] if row[4] is not None else row[3]) or "")


def _card_image(
    db: Session, game_id: int, kind: str, name: str, player_name: str, *,
    for_write: bool = False, branch: Optional[str] = None,
) -> Optional[Image]:
    for _, _, image in visible_card_images(
        db, game_id, player_name=player_name, image_type=kind, entity_name=name, for_write=for_write, branch=branch,
    ):
        return image
    return None


def image_status(
    db: Session, game_id: int, user_id: int, job_id: str, *, source_branch: str,
) -> CollectionImageStatus:
    _expire(db, game_id)
    job = db.query(Job).filter_by(game_id=game_id, user_id=user_id, job_id=job_id).first()
    if job is None:
        raise EntityNotFoundError("图片任务不存在")
    result = CollectionImageStatus.model_validate(job, from_attributes=True)
    if job.status == "succeeded":
        # SQLite can reuse an image ID after deletion, even for the same name.
        kind = str(job.entity_type)
        player = saved_player_name(db, game_id) if kind == "character" else ""
        image = _card_image(db, game_id, kind, str(job.name), player, branch=source_branch)
        if (
            image is None
            or image.image_id != job.image_id
            or StoredImage.capture(image).fingerprint() != job.result_fingerprint
        ):
            result = result.model_copy(
                update={
                    "status": "cancelled",
                    "image_id": None,
                    "error_message": "原图片已变更，请刷新后重试。",
                }
            )
        else:
            result.image_fingerprint = str(job.result_fingerprint)
    # Terminal rows have released their active key. Older receipts without a
    # recorded scope are valid only on the original, unrevised story.
    if not _belongs_to_scope(job, _saved_scope(db, game_id, source_branch)):
        raise ImageWriteConflict()
    return result


def submit_image(db: Session, command: ImageCommand, job_id: str, state: PlayerState) -> Submission:
    session = session_store.get(command.game_id, command.user_id)
    if session is None or session.game_loop.get_state() is not state:
        raise ImageWriteConflict()
    _expire(db, command.game_id)
    if not lock_image_game(db, command.game_id):
        raise EntityNotFoundError("游戏不存在")
    service = CollectionService(db)
    game = service.verify_game_ownership(command.game_id, command.user_id)
    if not _same_story(saved_scene_state(db, command.game_id), state):
        raise ImageWriteConflict()
    existing = db.get(Job, job_id)
    if existing:
        if existing.request_digest != command.digest(state) or not _belongs_to_scope(existing, _scope(state)):
            raise ImageWriteConflict()
        return Submission(existing.job_id)

    # Replays keep their receipt. A new edit must still target the displayed
    # version, even when another operation is already rendering this card.
    origin = None
    if command.image_fingerprint is not None:
        origin = _current_origin(db, command, state)
        if origin is None or origin.image.fingerprint() != command.image_fingerprint:
            raise ImageWriteConflict()

    key = command.active_key(state)
    active = db.query(Job).filter_by(active_key=key).first()
    if active:
        if active.request_digest != command.digest(state) or not _belongs_to_scope(active, _scope(state)):
            raise ImageWriteConflict()
        return Submission(active.job_id)

    if command.kind == "character":
        if command.feedback is not None:
            service.validate_character_for_regenerate(command.name, state)
        else:
            service.require_character(command.name, state)
    elif command.name not in (state.items if command.kind == "item" else state.landmarks):
        raise EntityNotFoundError("收集记录不存在")

    source = _RenderSource(
        session,
        session.game_loop,
        command.snapshot(state),
        getattr(state, command.kind + "s").get(command.name),
        cast(Optional[int], game.user_id),
        cast(Optional[datetime], game.created_at),
    )
    if not source.attached(command) or not source.persisted(db, command):
        raise ImageWriteConflict()
    origin = origin or _current_origin(db, command, state)
    if command.feedback is not None and (
        origin is None
        or (command.image_id is not None and origin.image.image_id != command.image_id)
    ):
        raise ImageWriteConflict()

    created = datetime.utcnow()
    job = Job(
        job_id=job_id,
        game_id=command.game_id,
        user_id=command.user_id,
        entity_type=command.kind,
        name=command.name,
        active_key=key,
        created_at=created,
        request_digest=command.digest(state),
        source_scope=_scope(state),
        redraw=command.feedback is not None,
    )
    if origin and command.feedback is None:
        # A fresh click after a lost response can arrive after the first job already succeeded.
        job.status, job.image_id, job.active_key = "succeeded", origin.image.image_id, None
        job.result_fingerprint = origin.image.fingerprint()
    db.add(job)
    db.commit()
    if origin is None or command.feedback is not None:
        try:
            future = get_image_thread_pool().submit(
                bind_current_context(_run, job_id, created, command, source, origin)
            )
            return Submission(job_id, future)
        except RuntimeError as exc:
            _fail(db, job_id, created, exc)
    return Submission(job_id)


def _current_origin(
    db: Session, command: ImageCommand, state: PlayerState,
) -> Optional[ImageWriteOrigin]:
    game = db.get(Game, command.game_id)
    if game is None:
        return None
    player = state.player_name or (state.character_settings or {}).get("player_name", "")
    image = _card_image(db, command.game_id, command.kind, command.name, player, for_write=True, branch=state.save_branch)
    return ImageWriteOrigin.capture(image, game) if image else None


def _fail(db: Session, job_id: str, created: datetime, error: Exception) -> None:
    db.rollback()
    if isinstance(error, ImageProviderServiceError):
        code, message = error.code, error.public_message
    elif isinstance(error, ImageContentError):
        code, message = "image_content_rejected", "图片未通过内容审核，请调整描述后重试。"
    elif isinstance(error, (ImageWriteConflict, EntityNotFoundError, PermissionDeniedError)):
        code, message = "collection_changed", str(error)
    else:
        code, message = "image_generation_failed", "图片生成失败，请稍后重试。"
    logger.warning("Collection image job failed: code=%s error=%s", code, type(error).__name__)
    db.query(Job).filter_by(job_id=job_id, created_at=created).filter(
        Job.active_key.isnot(None)
    ).update(
        {"active_key": None, "status": "failed", "error_code": code, "error_message": message},
        synchronize_session=False,
    )
    db.commit()


def _run(
    job_id: str,
    created: datetime,
    command: ImageCommand,
    source: _RenderSource,
    origin: Optional[ImageWriteOrigin],
) -> Optional[Exception]:
    with SessionLocal() as db:
        asset = None
        try:
            claimed = (
                db.query(Job)
                .filter_by(job_id=job_id, created_at=created, status="queued")
                .update({"status": "running"}, synchronize_session=False)
            )
            db.commit()
            if not claimed:
                return None

            service = CollectionService(db, defer_activation=True)
            if (
                not source.attached(command)
                or not source.persisted(db, command)
                or _current_origin(db, command, source.state) != origin
            ):
                raise ImageWriteConflict()
            db.close()
            asset = command.render(service, source.state, origin)
            db.close()
            # Match the router's lock order. Never hold a DB connection while
            # waiting for chapter edits, or a game lock during storage cleanup.
            with source.loop._daily_mutation_lock:
                _publish(db, job_id, created, command, source, origin, asset)
            if origin and (command.kind != "character" or origin.image.entity_key != "player_main"):
                service.image_service.delete_image_files([origin.image])
        except ImageWriteConflict:
            db.rollback()
            lock_image_game(db, command.game_id)
            if asset is not None:
                candidate = asset.reload(db, for_update=True)
                if candidate is not None and not candidate.is_active:
                    db.delete(candidate)
            db.query(Job).filter_by(job_id=job_id, created_at=created, status="running").update(
                {
                    "active_key": None,
                    "status": "cancelled",
                    "error_message": "收集记录或原图已变更，已取消生成。",
                },
                synchronize_session=False,
            )
            db.commit()
            if asset is not None:
                service.image_service.delete_image_files([asset])
        except Exception as exc:
            _fail(db, job_id, created, exc)
            return exc
        return None


def _publish(
    db: Session,
    job_id: str,
    created: datetime,
    command: ImageCommand,
    source: _RenderSource,
    origin: Optional[ImageWriteOrigin],
    asset: StoredImage,
) -> None:
    # The provider wrote only an inactive candidate. Re-check the receipt, game
    # and exact image under the same lock as deletion before showing anything.
    locked = lock_image_game(db, command.game_id)
    job = (
        db.query(Job)
        .filter_by(job_id=job_id, created_at=created, status="running")
        .with_for_update()
        .first()
    )
    candidate = asset.reload(db, for_update=True)
    valid = (
        locked
        and source.persisted(db, command)
        and job is not None
        and job.request_digest == command.digest(source.state)
        and _belongs_to_scope(job, _scope(source.state))
        and candidate is not None
        and not candidate.is_active
        and asset.game_id == command.game_id
        and command.accepts_candidate(asset)
        and candidate.entity_name == command.name
        and _current_origin(db, command, source.state) == origin
    )
    if not valid or job is None or candidate is None:
        raise ImageWriteConflict()

    if origin:
        previous = origin.reload(db, for_update=True)
        if previous is None:
            raise ImageWriteConflict()
        if command.kind == "character" and origin.image.entity_key == "player_main":
            previous.is_active = False
            batches = select(PortraitCandidateBatch.batch_id).where(
                PortraitCandidateBatch.game_id == command.game_id,
                PortraitCandidateBatch.user_id == command.user_id,
            )
            db.query(PortraitCandidateSlot).filter(
                PortraitCandidateSlot.batch_id.in_(batches),
                PortraitCandidateSlot.image_id == origin.image.image_id,
                PortraitCandidateSlot.status == "ready",
            ).update({"image_id": asset.image_id}, synchronize_session=False)
            db.query(PortraitSelection).filter_by(
                game_id=command.game_id, image_id=origin.image.image_id
            ).update({"image_id": asset.image_id}, synchronize_session=False)
            candidate.is_primary = previous.is_primary
        else:
            retire_collection_images(db, command.game_id, [previous])
    elif source.state.save_branch and asset.entity_key == "player_main":
        # A user explicitly replaced a blank, unverified portrait. Preserve the
        # pre-rewind choice until the new image succeeds, then switch atomically.
        if branch_visibility(db, command.game_id, source.state.save_branch) is not None:
            db.query(PortraitSelection).filter_by(game_id=command.game_id).update(
                {"image_id": asset.image_id, "is_user_selected": False}, synchronize_session=False
            )
            candidate.is_primary = True
    record_publication(candidate, source.state.save_branch)
    candidate.is_active = True
    job.source_scope = _scope(source.state)
    job.image_id, job.status, job.active_key = asset.image_id, "succeeded", None
    job.result_fingerprint = asset.fingerprint()
    db.flush()
    # A clock rollback can leave an older active image ahead of this candidate.
    # Roll back the whole switch while the original still owns its file.
    visible = _current_origin(db, command, source.state)
    if visible is None or visible.image != asset:
        raise ImageWriteConflict()
    with source.session.commit_lock:
        if not source.attached(command):
            raise ImageWriteConflict()
        db.commit()
