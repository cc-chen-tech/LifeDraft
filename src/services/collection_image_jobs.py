"""Short HTTP receipts for collection images. Only the worker calls the provider."""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy.orm import Session

from src.api.schemas import CollectionImageStatus
from src.database.models import CollectionImageJob as Job
from src.database.models import Game, Image, PortraitCandidateSlot, PortraitSelection, SessionLocal
from src.game.state import PlayerState
from src.observability.request_context import bind_current_context
from src.services.collection_service import (
    CollectionService,
    EntityNotFoundError,
    PermissionDeniedError,
    collection_image_types,
)
from src.services.image import ImageContentError, ImageProviderServiceError
from src.services.image.ownership import (
    ImageWriteConflict,
    ImageWriteOrigin,
    StoredImage,
    lock_image_game,
)
from src.services.image.scene_source import saved_scene_state
from src.services.image_service import get_image_thread_pool
from src.services.portrait_selection import selected_portrait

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

    def active_key(self, state: PlayerState) -> str:
        return f"{_scope(state)}{self.game_id}:{self.kind}:{self.name}"

    def digest(self, state: PlayerState) -> str:
        fields = [self.active_key(state), self.user_id, self.feedback, self.image_id]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def render(
        self,
        service: CollectionService,
        state: PlayerState,
        origin: Optional[ImageWriteOrigin],
    ) -> int:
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
            if not result:
                raise ValueError("未生成图片")
            return result
        if self.kind == "landmark":
            return service.generate_landmark_image(self.game_id, self.name, state)
        if self.feedback is not None:
            return service.regenerate_item_image(
                self.game_id, self.name, self.feedback, state, expected_origin=origin
            )
        return service.generate_item_image(self.game_id, self.name, state)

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
        if row.active_key and row.active_key.startswith(prefix)
    ]


def image_status(db: Session, game_id: int, user_id: int, job_id: str) -> CollectionImageStatus:
    _expire(db, game_id)
    job = db.query(Job).filter_by(game_id=game_id, user_id=user_id, job_id=job_id).first()
    if job is None:
        raise EntityNotFoundError("图片任务不存在")
    return CollectionImageStatus.model_validate(job, from_attributes=True)


def submit_image(db: Session, command: ImageCommand, job_id: str, state: PlayerState) -> Submission:
    _expire(db, command.game_id)
    if not lock_image_game(db, command.game_id):
        raise EntityNotFoundError("游戏不存在")
    service = CollectionService(db)
    service.verify_game_ownership(command.game_id, command.user_id)
    if not _same_story(saved_scene_state(db, command.game_id), state):
        raise ImageWriteConflict()
    existing = db.get(Job, job_id)
    if existing:
        if existing.request_digest != command.digest(state):
            raise ImageWriteConflict()
        return Submission(existing.job_id)

    key = command.active_key(state)
    active = db.query(Job).filter_by(active_key=key).first()
    if active:
        if active.request_digest != command.digest(state):
            raise ImageWriteConflict()
        return Submission(active.job_id)

    if command.kind == "character":
        if command.feedback is not None:
            service.validate_character_for_regenerate(command.name, state)
        else:
            service.require_character(command.name, state)
    elif command.name not in (state.items if command.kind == "item" else state.landmarks):
        raise EntityNotFoundError("收集记录不存在")

    snapshot = command.snapshot(state)
    origin = _current_origin(db, command)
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
        redraw=command.feedback is not None,
    )
    if origin and command.feedback is None:
        # A fresh click after a lost response can arrive after the first job already succeeded.
        job.status, job.image_id, job.active_key = "succeeded", origin.image.image_id, None
    db.add(job)
    db.commit()
    if origin is None or command.feedback is not None:
        try:
            future = get_image_thread_pool().submit(
                bind_current_context(_run, job_id, created, command, snapshot, origin)
            )
            return Submission(job_id, future)
        except RuntimeError as exc:
            _fail(db, job_id, created, exc)
    return Submission(job_id)


def _current_origin(db: Session, command: ImageCommand) -> Optional[ImageWriteOrigin]:
    game = db.get(Game, command.game_id)
    if game is None:
        return None
    if command.kind == "character":
        chosen = selected_portrait(db, command.game_id)
        if chosen is not None and chosen.entity_name == command.name:
            return ImageWriteOrigin.capture(chosen, game)
    image = (
        db.query(Image)
        .filter(
            Image.game_id == command.game_id,
            Image.entity_name == command.name,
            Image.image_type.in_(collection_image_types(command.kind)),
            Image.is_active.is_(True),
        )
        .order_by(Image.created_at.desc(), Image.image_id.desc())
        .first()
    )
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
    state: PlayerState,
    origin: Optional[ImageWriteOrigin],
) -> Optional[Exception]:
    with SessionLocal() as db:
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
            if origin and _current_origin(db, command) != origin:
                raise ImageWriteConflict()
            image_id = command.render(service, state, origin)
            image = db.get(Image, image_id)
            if not image or image.is_active or image.entity_name != command.name:
                raise ImageWriteConflict()
            asset = StoredImage.capture(image)
            _publish(db, service, job_id, created, command, state, origin, asset)
        except Exception as exc:
            _fail(db, job_id, created, exc)
            return exc
        return None


def _publish(
    db: Session,
    service: CollectionService,
    job_id: str,
    created: datetime,
    command: ImageCommand,
    state: PlayerState,
    origin: Optional[ImageWriteOrigin],
    asset: StoredImage,
) -> None:
    # The provider wrote only an inactive candidate. Re-check the receipt, game
    # and exact image under the same lock as deletion before showing anything.
    db.expire_all()
    locked = lock_image_game(db, command.game_id)
    game = db.get(Game, command.game_id)
    job = (
        db.query(Job)
        .filter_by(job_id=job_id, created_at=created, status="running")
        .with_for_update()
        .first()
    )
    candidate = asset.reload(db, for_update=True)
    saved = saved_scene_state(db, command.game_id)
    # Removing inventory and recording the exclusion is one save. Image cleanup is
    # best effort, so a missed cancellation alone must never authorize publication.
    excluded = (saved.get("collection_exclusions") or {}).get(f"{command.kind}s", [])
    valid = (
        locked
        and game is not None
        and game.user_id in (None, command.user_id)
        and job is not None
        and job.request_digest == command.digest(state)
        and candidate is not None
        and not candidate.is_active
        and asset.game_id == command.game_id
        and asset.image_type in collection_image_types(command.kind)
        and candidate.entity_name == command.name
        and _same_story(saved, state)
        and command.name not in excluded
        and _current_origin(db, command) == origin
    )
    if not valid or job is None or candidate is None:
        if candidate is not None and not candidate.is_active:
            db.delete(candidate)
        if job is not None:
            job.status, job.active_key = "cancelled", None
            job.error_message = "收集记录或原图已变更，已取消生成。"
        db.commit()
        service.image_service.delete_image_files([asset])
        return

    if origin:
        previous = origin.reload(db, for_update=True)
        if previous is None:
            raise ImageWriteConflict()
        previous.is_active = False
        if origin.image.entity_key == "player_main":
            db.query(PortraitCandidateSlot).filter_by(
                image_id=origin.image.image_id, status="ready"
            ).update({"image_id": asset.image_id}, synchronize_session=False)
            db.query(PortraitSelection).filter_by(
                game_id=command.game_id, image_id=origin.image.image_id
            ).update({"image_id": asset.image_id}, synchronize_session=False)
            candidate.is_primary = previous.is_primary
    candidate.is_active = True
    job.image_id, job.status, job.active_key = asset.image_id, "succeeded", None
    db.commit()
    if origin and origin.image.entity_key != "player_main":
        service.image_service.delete_image_files([origin.image])
