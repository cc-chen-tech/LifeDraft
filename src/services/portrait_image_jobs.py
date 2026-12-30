"""Durable main-character portrait generation jobs."""

import json
import logging
import threading
from contextlib import ExitStack
from datetime import datetime
from collections.abc import Callable
from typing import Any, Optional

from sqlalchemy import LargeBinary, Text
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session

from src.database.collection_snapshot import branch_visibility, record_publication
from src.database.models import (Game, GameState, Image,
                                 PortraitImageGenerationJob, PortraitCandidateSlot, PortraitSelection, SessionLocal)
from src.services.image import ImageContentError, ImageProviderServiceError, ImageServiceError, PortraitReferenceUnavailable
from src.services.image.ownership import StoredImage
from src.services.image_service import ImageService, get_image_thread_pool
from src.observability.request_context import bind_current_context
from src.observability.diagnostics import diagnostic_context, emit_diagnostic

logger = logging.getLogger(__name__)

ACTIVE_JOB_STATUSES = ("queued", "running")
_job_lock = threading.Lock()
_scheduled_job_ids: set[int] = set()
_reschedule_requested_ids: set[int] = set()


def _job_diagnostic_fields(job, *, next_attempt=False):
    """Reconstruct identity from durable data, including after process restart."""
    job_id = int(job.job_id)
    attempt = int(job.attempt_count or 0) + int(next_attempt)
    return dict(user_id=int(job.user_id), game_id=int(job.game_id), job_id=job_id,
                job_type="portrait_image", operation_id=f"portrait-job-{job_id}",
                request_id=f"portrait-job-{job_id}", feature="image_generation",
                operation=(job.request_json or {}).get("operation", "generate"),
                attempt_id=f"portrait-job-{job_id}-attempt-{attempt}")


def _attempt_identity(job):
    return {
        "game_id": job.game_id, "user_id": job.user_id,
        "created_at": job.created_at, "attempt_count": job.attempt_count,
    }


def _record_job_failure(db, job_id, error, *, phase="generation", attempt=None):
    # Log before touching the database: reporting must survive a second DB fault.
    error_code, error_message = _safe_failure(error)
    emit_diagnostic("portrait_job_finished", phase=phase, outcome="failed",
                    error=error, job_id=job_id, error_code=error_code, persisted=False)
    try:
        db.rollback()
        query = db.query(PortraitImageGenerationJob).filter_by(job_id=job_id)
        if attempt:
            query = query.filter_by(status="running", **attempt)
        else:
            query = query.filter_by(status="queued")
        changed = query.update(
            {"status": "failed", "error_code": error_code, "error_message": error_message},
            synchronize_session=False,
        )
        db.commit()
        emit_diagnostic("portrait_job_failure_persistence", phase="persistence",
                        outcome="succeeded", job_id=job_id, persisted=bool(changed))
    except Exception as persistence_error:
        emit_diagnostic("portrait_job_failure_persistence", phase="persistence", outcome="failed",
                        error=persistence_error, job_id=job_id, error_code=error_code, persisted=False)
        raise


def _claim_portrait_job(db, job):
    # Only one scheduler delivery may start a paid attempt. Startup recovery
    # requeues an interrupted job explicitly.
    claimed = db.query(PortraitImageGenerationJob).filter_by(
        job_id=job.job_id, game_id=job.game_id, user_id=job.user_id, status="queued",
    ).update({
        "status": "running",
        "attempt_count": PortraitImageGenerationJob.attempt_count + 1,
        "error_code": None,
        "error_message": None,
    }, synchronize_session=False)
    db.commit()
    if not claimed:
        return False
    db.refresh(job)
    return True


def _portrait_source(db: Session, game_id: int) -> tuple[Optional[int], Optional[str]]:
    latest = (
        db.query(GameState.state_json)
        .filter(GameState.game_id == game_id)
        .order_by(GameState.state_id.desc())
        .first()
    )
    if latest is not None:
        state = latest[0] or {}
    else:
        game = db.query(Game).filter(Game.game_id == game_id).first()
        state = game.initial_state if game is not None else {}
    settings = state.get("character_settings") if isinstance(state, dict) else None
    origin = settings.get("story_origin") if isinstance(settings, dict) else None
    revision = origin.get("revision") if isinstance(origin, dict) else None
    branch = state.get("save_branch") if isinstance(state, dict) else None
    return (
        int(revision) if isinstance(revision, int) and not isinstance(revision, bool) else None,
        branch if isinstance(branch, str) and branch else None,
    )


def _job_origin_revision(request: dict[str, Any]) -> Optional[int]:
    value = request.get("origin_revision")
    if value is None:
        context = request.get("extra_context")
        value = context.get("origin_revision") if isinstance(context, dict) else None
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _valid_origin_fields(request: Any) -> bool:
    if not isinstance(request, dict):
        return False
    branch = request.get("save_branch")
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        return False
    context = request.get("extra_context")
    if context is not None and not isinstance(context, dict):
        return False
    return all(value is None or type(value) is int for value in (
        request.get("origin_revision"), (context or {}).get("origin_revision"),
    ))


def _portrait_origin_columns(db: Session) -> tuple[Any, Any]:
    # SQLite can contain malformed JSON, invalid UTF-8 or a damaged date.
    # Project just the raw fields so each task can be checked independently.
    job = PortraitImageGenerationJob
    if db.get_bind().dialect.name == "sqlite":
        return sql_cast(job.request_json, LargeBinary), sql_cast(job.created_at, LargeBinary)
    return sql_cast(job.request_json, Text), job.created_at


def _decode_portrait_origin(encoded: Any, stamp: Any) -> Optional[tuple[dict[str, Any], datetime]]:
    try:
        request = json.loads(encoded)
        created = datetime.fromisoformat(stamp.decode()) if isinstance(stamp, bytes) else stamp
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(created, datetime) or created.tzinfo is not None or not _valid_origin_fields(request):
        return None
    return request, created


def _origin_is_current(
    db: Session, job: Optional[PortraitImageGenerationJob], *, selected_slot: bool = False
) -> bool:
    if job is None or not _valid_origin_fields(job.request_json):
        return False
    return _origin_matches_game(
        db, int(job.game_id), int(job.user_id), job.created_at, job.request_json, selected_slot=selected_slot,
    )


def _origin_matches_game(
    db: Session, game_id: int, user_id: int, created: datetime, request: dict[str, Any],
    *, selected_slot: bool = False,
) -> bool:
    game = db.query(Game.user_id, Game.created_at).filter_by(game_id=game_id).first()
    # Match verify_game_ownership for authenticated jobs on legacy, unassigned saves.
    if game is None or (game.user_id is not None and game.user_id != user_id):
        return False
    if game.created_at and created and game.created_at > created:
        return False
    return _matches_portrait_source(request, _portrait_source(db, game_id), selected_slot=selected_slot)


def _matches_portrait_source(
    request: dict[str, Any], source: tuple[Optional[int], Optional[str]], *, selected_slot: bool,
) -> bool:
    requested = _job_origin_revision(request)
    revision, branch = source
    # A restored portrait may still own a ready slot from an older branch.
    # That permits editing the selected image, never resuming its old job.
    if not selected_slot and request.get("save_branch") != branch:
        return False
    return requested == revision or ("origin_revision" not in request and requested is None)


def _mark_superseded(db: Session, job: PortraitImageGenerationJob) -> None:
    fields = _job_diagnostic_fields(job)
    job.status = "failed"
    job.error_code = "story_origin_superseded"
    job.error_message = "故事起点已更新，旧人物形象任务已作废"
    db.commit()
    emit_diagnostic("portrait_job_finished", phase="origin_fence", outcome="superseded",
                    **fields, error_code="story_origin_superseded", persisted=True)


def _source_portrait(db, game_id, request):
    image = db.get(Image, int(request["source_image_id"]), populate_existing=True)
    if (image is None or image.game_id != game_id or not image.is_active
            or image.image_type != "character" or image.entity_key != "player_main"):
        return None
    scope = branch_visibility(db, game_id)
    if scope is not None and not scope.permits("player", image):
        return None
    expected = request.get("source_fingerprint")
    if expected is not None and expected != StoredImage.capture(image).fingerprint():
        return None
    return image


def _reject_changed_portrait(db, job):
    job.status, job.error_code = "failed", "portrait_source_superseded"
    job.error_message = "原人物形象已更新，请从当前形象重新开始"
    db.commit()
    emit_diagnostic("portrait_job_finished", phase="origin_fence", outcome="superseded",
                    error_code="portrait_source_superseded", persisted=True)


def _active_portraits(db, game_id):
    return db.query(Image).filter_by(
        game_id=game_id, image_type="character", entity_key="player_main", is_active=True
    ).all()


class PortraitImageJobService:
    """Create and read durable portrait jobs with process-local de-duplication."""

    def __init__(self, db: Session):
        self.db = db

    def enqueue(
        self, user_id: int, request_json: dict[str, Any]
    ) -> tuple[PortraitImageGenerationJob, bool]:
        request_json = dict(request_json)
        game_id = int(request_json["game_id"])
        current_revision, branch = _portrait_source(self.db, game_id)
        request_json.pop("save_branch", None)
        if branch:
            request_json["save_branch"] = branch
        if current_revision is not None or request_json.get("operation") in (
            "regenerate", "regenerate_fresh"
        ):
            request_json["origin_revision"] = current_revision
        entity_key = str(request_json.get("entity_key") or "player_main")

        with _job_lock:
            # Capture the identity of the edited slot before calling a provider.
            # An absent slot is deliberately legacy single-image behavior.
            source_id = request_json.get("source_image_id")
            if source_id is not None:
                source = _source_portrait(self.db, game_id, request_json)
                if source is None:
                    raise ValueError("原人物形象已更新，请从当前形象重新开始")
                request_json["source_fingerprint"] = StoredImage.capture(source).fingerprint()
                slot = self.db.query(PortraitCandidateSlot).filter_by(
                    image_id=source_id, status="ready").first()
                if slot is not None:
                    from src.services.portrait_selection import selected_portrait, is_selectable_candidate
                    selected = selected_portrait(self.db, game_id)
                    if (selected is None or selected.image_id != source_id
                            or not is_selectable_candidate(self.db, game_id, source_id)):
                        raise ValueError("只能从当前选中的形象开始")
                    request_json["source_batch_id"] = slot.batch_id
                    request_json["source_slot_index"] = slot.slot_index
            existing_jobs = (
                self.db.query(PortraitImageGenerationJob)
                .filter(
                    PortraitImageGenerationJob.game_id == game_id,
                    PortraitImageGenerationJob.user_id == user_id,
                    PortraitImageGenerationJob.entity_key == entity_key,
                    PortraitImageGenerationJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .order_by(PortraitImageGenerationJob.created_at.desc())
                .all()
            )
            existing = next((
                item for item in existing_jobs
                if (item.request_json or {}).get("operation", "generate") == request_json.get("operation", "generate")
                and (item.request_json or {}).get("source_image_id") == source_id
                and (item.request_json or {}).get("source_fingerprint") == request_json.get("source_fingerprint")
            ), None)
            if existing:
                if _origin_is_current(self.db, existing):
                    emit_diagnostic("portrait_job_queued", phase="enqueue", outcome="reused",
                                    job_id=existing.job_id, game_id=game_id, user_id=user_id, persisted=True)
                    return existing, True
                _mark_superseded(self.db, existing)

            job = PortraitImageGenerationJob(
                game_id=game_id,
                user_id=user_id,
                entity_key=entity_key,
                request_json=request_json,
                status="queued",
            )
            self.db.add(job)
            self.db.commit()
            self.db.refresh(job)
            emit_diagnostic("portrait_job_queued", phase="enqueue", outcome="queued",
                            job_id=job.job_id, game_id=game_id, user_id=user_id, persisted=True)
            return job, False

    def latest_for_game(
        self, user_id: int, game_id: int
    ) -> Optional[PortraitImageGenerationJob]:
        job = (
            self.db.query(PortraitImageGenerationJob)
            .filter(
                PortraitImageGenerationJob.user_id == user_id,
                PortraitImageGenerationJob.game_id == game_id,
                PortraitImageGenerationJob.entity_key == "player_main",
            )
            .order_by(PortraitImageGenerationJob.created_at.desc())
            .first()
        )
        return job if _origin_is_current(self.db, job) else None


def requeue_interrupted_portrait_jobs(db: Session) -> list[int]:
    """Return running jobs to the queue after a process restart."""
    jobs = (
        db.query(PortraitImageGenerationJob)
        .filter(PortraitImageGenerationJob.status == "running")
        .all()
    )
    job_ids = [int(job.job_id) for job in jobs]
    if job_ids:
        for job in jobs:
            job.status = "queued"
        db.commit()
        for job in jobs:
            emit_diagnostic("portrait_job_recovered", phase="recovery", outcome="queued",
                            **_job_diagnostic_fields(job), persisted=True)
    return job_ids


def _safe_failure(error: Exception) -> tuple[str, str]:
    if isinstance(error, ImageProviderServiceError):
        return error.code, error.public_message
    if isinstance(error, PortraitReferenceUnavailable):
        return "portrait_reference_unavailable", str(error)
    if isinstance(error, ImageContentError):
        return "image_content_rejected", "人物形象生成未通过内容检查，请修改设定后重试"
    return "image_generation_failed", "人物形象生成失败，请稍后重试"


def run_portrait_image_job(
    job_id: int,
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    image_service_factory: Callable[[Session], ImageService] = ImageService,
) -> None:
    """Run one persisted job using a session owned by the worker thread."""
    db = session_factory()
    contexts = ExitStack()
    delegated = False
    attempt = None
    diagnostic_phase = "persistence"
    try:
        job = db.get(PortraitImageGenerationJob, job_id)
        if job is None or job.status != "queued":
            return
        contexts.enter_context(diagnostic_context(**_job_diagnostic_fields(job, next_attempt=True)))

        if (job.request_json or {}).get("operation") == "candidate_batch":
            from src.services.portrait_candidate_jobs import run_candidate_batch
            db.close()
            delegated = True
            run_candidate_batch(job_id, session_factory=session_factory,
                                image_service_factory=image_service_factory)
            return

        if not _origin_is_current(db, job):
            _mark_superseded(db, job)
            return

        if not _claim_portrait_job(db, job):
            return
        emit_diagnostic("portrait_job_started", phase="generation", outcome="running",
                        attempt=job.attempt_count)

        request = dict(job.request_json)
        game_id = int(job.game_id)
        attempt = _attempt_identity(job)
        operation = request.get("operation", "generate")
        if operation != "generate":
            source = _source_portrait(db, game_id, request)
            # A legacy queued redraw has no fingerprint. Its source still
            # cannot have been created after the job was enqueued.
            if source is None or (
                not request.get("source_fingerprint")
                and source.created_at and job.created_at and source.created_at > job.created_at
            ):
                _reject_changed_portrait(db, job)
                return
            request["source_fingerprint"] = StoredImage.capture(source).fingerprint()
        previous = {StoredImage.capture(row) for row in _active_portraits(db, game_id)}
        diagnostic_phase = "generation"
        image_service = image_service_factory(db)
        if operation == "regenerate":
            images = image_service.regenerate_image(
                image_id=int(request["source_image_id"]),
                feedback=request.get("feedback"),
                new_description=request.get("new_description"),
                defer_activation=True,
            )
        elif operation == "regenerate_fresh":
            images = image_service.regenerate_fresh_image(
                image_id=int(request["source_image_id"]),
                use_deepseek_prompt=bool(request.get("use_deepseek_prompt", True)),
                defer_activation=True,
            )
        elif operation == "generate":
            images = image_service.generate_character_image(
                game_id=game_id,
                defer_activation=True,
                name=str(request["entity_name"]),
                description=str(request["description"]),
                era=str(request.get("era") or "现代"),
                entity_key="player_main",
                metadata=request.get("extra_context"),
                num_images=1,
                feedback=request.get("feedback"),
            )
        else:
            raise ImageServiceError("unsupported portrait job operation")
        if not images or images[0].image_id is None:
            raise ImageServiceError("no image was persisted")

        diagnostic_phase = "persistence"

        # expire_all() can attach a different row to the provider's object if
        # an image id has been reused. Carry its file identity across the lock.
        asset = StoredImage.capture(images[0])
        from src.services.portrait_candidate_jobs import _lock_game
        _lock_game(db, game_id)
        db.expire_all()
        db.refresh(job)
        if attempt != _attempt_identity(job):
            db.rollback()
            return
        candidate = asset.reload(db)
        if (candidate is None or asset.game_id != game_id
                or asset.image_type != "character" or asset.entity_key != "player_main"):
            if job.status == "running":
                _reject_changed_portrait(db, job)
            return
        if job.status != "running" or not _origin_is_current(db, job):
            candidate.is_active = False
            if job.status == "running":
                _mark_superseded(db, job)
            else:
                db.commit()
                emit_diagnostic("portrait_job_finished", phase="origin_fence", outcome="superseded",
                                reason="job_no_longer_running", persisted=True)
            image_service.delete_image_files([asset])
            return

        old_images: list[Image] = []
        if operation == "generate" or "source_batch_id" not in request:
            active = _active_portraits(db, game_id)
            if previous != {StoredImage.capture(row) for row in active if row.image_id != asset.image_id}:
                _reject_changed_portrait(db, job)
                image_service.delete_image_files([asset])
                return
        if operation == "generate":
            for old_image in active:
                old_image.is_active = False
        else:
            source = _source_portrait(db, game_id, request)
            if source is None:
                _reject_changed_portrait(db, job)
                image_service.delete_image_files([asset])
                return
            source_slot = None
            if "source_batch_id" in request:
                from src.services.portrait_selection import is_selectable_candidate
                source_slot = db.get(
                    PortraitCandidateSlot, (request["source_batch_id"], request["source_slot_index"])
                )
                source_id = int(request["source_image_id"])
                if (source_slot is None or source_slot.status != "ready"
                        or source_slot.image_id != source_id
                        or not is_selectable_candidate(db, int(job.game_id), source_id)):
                    candidate.is_active = False
                    _reject_changed_portrait(db, job)
                    image_service.delete_image_files([asset])
                    return
                source_slot.image_id = candidate.image_id
                source.is_active = False
                # Compare-and-swap preserves a selection made during generation.
                db.query(PortraitSelection).filter_by(
                    game_id=job.game_id, image_id=source_id).update(
                        {"image_id": candidate.image_id}, synchronize_session=False)
                # Retain source files: durable batch/job history still references
                # them. Unrelated candidates must never be deleted.
            else:
                old_images = (
                    db.query(Image)
                    .filter(
                        Image.game_id == job.game_id,
                        Image.image_type == "character",
                        Image.entity_key == "player_main",
                        Image.is_active.is_(True),
                        Image.image_id != candidate.image_id,
                        ~Image.image_id.in_(db.query(PortraitCandidateSlot.image_id).filter(
                            PortraitCandidateSlot.image_id.isnot(None))),
                    )
                    .all()
                )
            for old_image in old_images:
                old_image.is_active = False
            if source_slot is None:
                db.query(PortraitSelection).filter_by(
                    game_id=job.game_id, image_id=int(request["source_image_id"])).update(
                        {"image_id": candidate.image_id}, synchronize_session=False)
        record_publication(candidate, request.get("save_branch"))
        candidate.is_active = True
        retired = [StoredImage.capture(image) for image in old_images]
        completed_image_id = asset.image_id
        job.image_id = completed_image_id
        job.status = "succeeded"
        db.commit()
        if retired:
            image_service.delete_image_files(retired)
        logger.info("portrait image job completed job_id=%s status=succeeded", job_id)
        emit_diagnostic("portrait_job_finished", phase="persistence", outcome="succeeded",
                        asset_id=completed_image_id, persisted=True)
    except Exception as error:
        if delegated:
            raise
        _record_job_failure(db, job_id, error, phase=diagnostic_phase, attempt=attempt)
    finally:
        try:
            db.close()
        finally:
            contexts.close()


def schedule_portrait_image_job(job_id: int) -> None:
    """Coalesce deliveries without dropping a retry during worker cleanup."""
    with _job_lock:
        if job_id in _scheduled_job_ids:
            # A terminal job may already have been committed back to queued
            # while the previous callback still owns its scheduling marker.
            _reschedule_requested_ids.add(job_id)
            return
        _scheduled_job_ids.add(job_id)

    def _run() -> None:
        try:
            run_portrait_image_job(job_id)
        finally:
            with _job_lock:
                _scheduled_job_ids.discard(job_id)
                reschedule = job_id in _reschedule_requested_ids
                _reschedule_requested_ids.discard(job_id)
            if reschedule:
                # Submit outside the lock. If another caller wins this handoff,
                # it receives the marker and our request is coalesced again.
                # The persisted job claim prevents extra provider execution.
                schedule_portrait_image_job(job_id)

    try:
        future = get_image_thread_pool().submit(bind_current_context(_run))

        def observe(completed):
            try:
                completed.result()
            except BaseException as error:
                emit_diagnostic("portrait_worker_crashed", phase="worker", outcome="failed",
                                error=error, job_id=job_id, job_type="portrait_image",
                                operation_id=f"portrait-job-{job_id}")
        future.add_done_callback(observe)
    except Exception as error:
        with _job_lock:
            _scheduled_job_ids.discard(job_id)
            _reschedule_requested_ids.discard(job_id)
        emit_diagnostic("portrait_worker_crashed", phase="scheduling", outcome="failed",
                        error=error, job_id=job_id, job_type="portrait_image",
                        operation_id=f"portrait-job-{job_id}")
        raise


def recover_pending_portrait_image_jobs() -> list[int]:
    """Requeue interrupted jobs then schedule all durable queued jobs at startup."""
    db = SessionLocal()
    try:
        requeue_interrupted_portrait_jobs(db)
        queued_ids = [
            int(job_id)
            for job_id, in db.query(PortraitImageGenerationJob.job_id)
            .filter(PortraitImageGenerationJob.status == "queued")
            .all()
        ]
    finally:
        db.close()

    for job_id in queued_ids:
        schedule_portrait_image_job(job_id)
    return queued_ids
