"""Durable, independently recoverable protagonist portrait candidate batches."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from contextlib import ExitStack
import logging
from threading import BoundedSemaphore
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.ai.prompt_sanitizer import sanitize_user_input
from src.api.schemas import PortraitCandidateBatchResponse, PortraitCandidateSlotResponse
from src.database.collection_snapshot import record_publication
from src.database.models import (Game, GameState, Image, PortraitCandidateBatch,
                                 PortraitCandidateSlot, PortraitImageGenerationJob,
                                 PortraitSelection, SessionLocal)
from src.observability.request_context import bind_current_context, current_request_context
from src.services.image.ownership import StoredImage, snapshot_image_ids
from src.services.image_service import ImageService
from src.services.portrait_image_jobs import (
    _attempt_identity, _claim_portrait_job, _job_diagnostic_fields,
    _decode_portrait_origin, _origin_is_current, _origin_matches_game,
    _portrait_origin_columns, _record_job_failure, _safe_failure,
)
from src.services.portrait_selection import selected_portrait, selected_portrait_id, set_default_portrait
from src.observability.diagnostics import diagnostic_context, emit_diagnostic

logger = logging.getLogger(__name__)
_candidate_slot_capacity = BoundedSemaphore(3)
DIRECTIONS = (
    "方案一：偏柔和的椭圆脸，整齐收束的发式，简洁素雅的衣着搭配；遵循共同角色设定与时代文化。",
    "方案二：偏方正的脸部轮廓，层次分明的发式，利落的衣着搭配；遵循共同角色设定与时代文化。",
    "方案三：偏圆润的脸部轮廓，自然蓬松的发式，细节丰富的衣着搭配；遵循共同角色设定与时代文化。",
)


def _owned_game(db, game_id, user_id):
    game = db.get(Game, game_id)
    if game is None or game.user_id != user_id:
        raise HTTPException(status_code=404, detail="游戏不存在或无权访问")
    return game


def _lock_game(db, game_id):
    # A real database write serializes enqueue/retry across processes, including
    # SQLite (where SELECT FOR UPDATE does not acquire a row lock).
    return db.query(Game).filter_by(game_id=game_id).update(
        {Game.game_id: Game.game_id}, synchronize_session=False) == 1


def _visual_text(value: object, limit: int) -> str:
    """Bound each visual detail independently. Never stringify nested story data."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return sanitize_user_input(" ".join(str(value).split()), enforce_length=False)[:limit]


def _candidate_visuals(settings: dict[str, Any], fallback_era: str = "") -> tuple[str, str]:
    """Read the frozen settings for both new batches and retries of old JSON descriptions."""
    origin = settings.get("story_origin") or {}
    era = settings.get("era") or {}
    era_fields = era if isinstance(era, dict) else {}
    period = (origin.get("era_description") or era_fields.get("era_name")
              or era_fields.get("era_description") or era_fields.get("era")
              or (era if isinstance(era, str) else None))
    period = _visual_text(period, 120)
    year = _visual_text(origin.get("start_date") or era_fields.get("year"), 4)
    if year.isdigit() and year not in period:
        period = f"{year}年，{period}" if period else f"{year}年"
    period = period or _visual_text(fallback_era, 120) or "现代"

    age = settings.get("age")
    if isinstance(age, dict):
        age = age.get("age", age.get("age_range"))
    age = _visual_text(origin.get("starting_age", age), 16)
    gender = settings.get("gender")
    if isinstance(gender, dict):
        gender = gender.get("gender")

    facts = [age + "岁" if age.isdigit() else age, _visual_text(gender, 16)]
    appearance = settings.get("appearance")
    if isinstance(appearance, dict):
        for key in ("clothing", "typical_outfit", "clothing_style", "style", "face", "face_shape",
                    "hair", "hair_style", "hair_color", "eyes", "height", "build", "body_type",
                    "skin_tone", "description"):
            facts.append(_visual_text(appearance.get(key), 36))
    else:
        facts.append(_visual_text(appearance, 180))
    facts.append(_visual_text(settings.get("clothing"), 64))
    return period, "，".join(filter(None, facts))


def _snapshot(db, game):
    latest = db.query(GameState).filter_by(game_id=game.game_id).order_by(GameState.state_id.desc()).first()
    state = deepcopy((latest.state_json if latest else game.initial_state) or {})
    settings = state.get("character_settings") or {}
    identity = settings.get("identity") or {}
    origin = settings.get("story_origin") or {}
    revision = origin.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = None
    era, description = _candidate_visuals(settings)
    return {
        "operation": "candidate_batch", "game_id": game.game_id,
        **({"save_branch": state["save_branch"]} if state.get("save_branch") else {}),
        "snapshot_version": 2, "origin_revision": revision,
        "name": state.get("player_name") or identity.get("name") or "主角",
        "era": era, "description": description, "character_settings": settings,
    }


def _active_batch(db, game_id):
    return db.query(PortraitCandidateBatch).filter(
        PortraitCandidateBatch.game_id == game_id,
        PortraitCandidateBatch.active_key.isnot(None),
    ).order_by(PortraitCandidateBatch.batch_id.desc()).first()


def _supersede(db, job, batch):
    fields = _job_diagnostic_fields(job)
    batch_id = batch.batch_id
    job.status = "failed"
    job.error_code = "story_origin_superseded"
    job.error_message = "故事起点已更新，旧人物形象任务已作废"
    batch.active_key = None
    for slot in db.query(PortraitCandidateSlot).filter_by(batch_id=batch.batch_id):
        if slot.status != "ready":
            slot.status, slot.error_code = "failed", "story_origin_superseded"
    db.commit()
    emit_diagnostic("portrait_job_finished", phase="origin_fence", outcome="superseded",
                    **fields, batch_id=batch_id, error_code="story_origin_superseded", persisted=True)


def _batch_job(db, batch):
    jobs = PortraitImageGenerationJob
    job = db.query(
        jobs.job_id, jobs.status, jobs.error_code, jobs.error_message, *_portrait_origin_columns(db),
    ).filter(jobs.job_id == batch.job_id, jobs.game_id == batch.game_id, jobs.user_id == batch.user_id).first()
    origin = _decode_portrait_origin(job[-2], job[-1]) if job else None
    return job, origin


def _require_batch_job(db, batch):
    # Missing evidence is not a change of origin. A duplicate initial POST
    # must not retire an active job or start a second paid batch.
    _, origin = _batch_job(db, batch)
    if origin is None:
        db.rollback()
        raise HTTPException(status_code=409, detail="无法确认原候选批次，未发起新的生成")
    return db.get(PortraitImageGenerationJob, batch.job_id, populate_existing=True)


def enqueue_candidate_batch(db: Session, user_id: int, game_id: int, mode: str):
    if mode not in ("initial", "fresh"):
        raise HTTPException(status_code=422, detail="无效的候选批次模式")
    game = _owned_game(db, game_id, user_id)
    _lock_game(db, game_id)
    snapshot = _snapshot(db, game)
    revision = snapshot["origin_revision"]
    active = _active_batch(db, game_id)
    if active is not None:
        existing = _require_batch_job(db, active)
        if active.origin_revision == revision and _origin_is_current(db, existing):
            db.commit()
            return existing
        _supersede(db, existing, active)
        # Reacquire after the supersession commit before inspecting/creating.
        return enqueue_candidate_batch(db, user_id, game_id, mode)
    if mode == "initial":
        previous = db.query(PortraitCandidateBatch).filter_by(
            game_id=game_id, origin_revision=revision, mode="initial",
        ).order_by(PortraitCandidateBatch.batch_id.desc()).first()
        if previous is not None:
            existing = _require_batch_job(db, previous)
            if _origin_is_current(db, existing):
                # Failed slots are retried explicitly. A lost response must
                # never start a second batch for the same origin.
                db.commit()
                return existing
    key = f"initial:{game_id}:{revision}" if mode == "initial" else f"fresh:{game_id}"
    job = PortraitImageGenerationJob(
        game_id=game_id, user_id=user_id, entity_key="player_main", request_json=snapshot, status="queued"
    )
    try:
        db.add(job)
        db.flush()
        batch = PortraitCandidateBatch(
            game_id=game_id, user_id=user_id, job_id=job.job_id,
            mode=mode, origin_revision=revision, active_key=key,
        )
        db.add(batch)
        db.flush()
        db.add_all([PortraitCandidateSlot(batch_id=batch.batch_id, slot_index=i) for i in range(3)])
        db.commit()
        emit_diagnostic("portrait_job_queued", phase="enqueue", outcome="queued",
                        job_id=job.job_id, batch_id=batch.batch_id, game_id=game_id, user_id=user_id, persisted=True)
        return job
    except IntegrityError:
        db.rollback()
        existing = db.query(PortraitCandidateBatch).filter_by(active_key=key).first()
        if existing is None:
            raise
        other = _require_batch_job(db, existing)
        if not _origin_is_current(db, other):
            raise HTTPException(status_code=409, detail="存档已更新，请刷新后重试")
        return other


def retry_candidate_batch(db, batch_id, user_id):
    batch = db.get(PortraitCandidateBatch, batch_id)
    if batch is None or batch.user_id != user_id:
        raise HTTPException(status_code=404, detail="候选批次不存在")
    _owned_game(db, batch.game_id, user_id)
    _lock_game(db, batch.game_id)
    db.refresh(batch)
    job = _require_batch_job(db, batch)
    if not _origin_is_current(db, job):
        db.rollback()
        raise HTTPException(status_code=409, detail="故事起点已更新，请生成新的候选批次")
    active = _active_batch(db, batch.game_id)
    if active is not None and active.batch_id != batch_id:
        db.rollback()
        raise HTTPException(status_code=409, detail="另一候选批次正在生成")
    if job.status in ("queued", "running", "succeeded"):
        db.commit()
        return job
    batch.active_key = (f"initial:{batch.game_id}:{batch.origin_revision}"
                        if batch.mode == "initial" else f"fresh:{batch.game_id}")
    for slot in db.query(PortraitCandidateSlot).filter_by(batch_id=batch_id):
        if slot.status != "ready":
            slot.status, slot.error_code = "queued", None
    job.status, job.error_code, job.error_message = "queued", None, None
    db.commit()
    emit_diagnostic("portrait_job_queued", phase="retry", outcome="queued",
                    job_id=job.job_id, batch_id=batch_id, game_id=batch.game_id, user_id=user_id, persisted=True)
    return job


def candidate_batch_state(db, game_id, user_id):
    _owned_game(db, game_id, user_id)
    batch = db.query(PortraitCandidateBatch).filter_by(game_id=game_id, user_id=user_id).order_by(
        PortraitCandidateBatch.batch_id.desc()).first()
    return _batch_state(db, batch, polling=True) if batch is not None else None


def _batch_state(db, batch, *, polling=False):
    job, origin = _batch_job(db, batch)
    slots = db.query(PortraitCandidateSlot).filter_by(batch_id=batch.batch_id).order_by(
        PortraitCandidateSlot.slot_index).all()
    selected_id = selected_portrait_id(db, batch.game_id)
    # A rewind can replace the selection while the slots are being read.
    if origin is None or not _origin_matches_game(db, batch.game_id, batch.user_id, origin[1], origin[0]):
        # A previous branch's completed batch cannot acknowledge a new POST.
        if polling:
            return None
        raise HTTPException(status_code=409, detail="存档已更新，请刷新后重试")
    return PortraitCandidateBatchResponse(
        batch_id=batch.batch_id, job_id=job.job_id, game_id=batch.game_id,
        mode=batch.mode, origin_revision=batch.origin_revision, status=job.status,
        completed_count=sum(slot.status == "ready" for slot in slots),
        selected_image_id=selected_id,
        error_code=job.error_code, error_message=job.error_message,
        slots=[PortraitCandidateSlotResponse(
            slot_index=s.slot_index, status=s.status, image_id=s.image_id, error_code=s.error_code
        ) for s in slots],
    )


def _saved_image(db, batch, slot):
    # Constrain by game/type/entity before scanning JSON for SQLite portability.
    images = db.query(Image).filter_by(
        game_id=batch.game_id, image_type="character", entity_key="player_main"
    ).order_by(Image.image_id).all()
    return next((image for image in images if (image.metadata_json or {}).get("batch_id") == batch.batch_id
                 and (image.metadata_json or {}).get("slot_index") == slot.slot_index), None)


def _discard_stale_candidate_images(db, batch, image_service_factory):
    """Remove unreferenced files after all slots of a superseded batch stop."""
    if not _lock_game(db, batch.game_id):
        return
    db.refresh(batch)
    referenced = {slot.image_id for slot in db.query(PortraitCandidateSlot).filter_by(
        batch_id=batch.batch_id) if slot.image_id is not None}
    job = db.get(PortraitImageGenerationJob, batch.job_id)
    if job.image_id is not None:
        referenced.add(job.image_id)
    selection = db.get(PortraitSelection, batch.game_id)
    if selection is not None:
        referenced.add(selection.image_id)
    images = db.query(Image).filter_by(
        game_id=batch.game_id, image_type="character", entity_key="player_main",
        is_active=False,
    ).populate_existing().all()
    stale = [image for image in images
             if image.image_id not in referenced
             and (image.metadata_json or {}).get("batch_id") == batch.batch_id]
    if not stale:
        return
    retained = snapshot_image_ids(db, batch.game_id, map(StoredImage.capture, stale))
    retired = []
    for image in stale:
        if image.image_id not in retained:
            retired.append(StoredImage.capture(image))
            db.delete(image)
    db.commit()
    image_service_factory(db).delete_image_files(retired)


def _run_candidate_slot(job_id, index, *, session_factory, image_service_factory):
    # Bound provider calls and database sessions across batches in this process.
    with _candidate_slot_capacity:
        _process_candidate_slot(job_id, index, session_factory=session_factory,
                                image_service_factory=image_service_factory)


def _process_candidate_slot(job_id, index, *, session_factory, image_service_factory):
    db = session_factory()
    contexts = ExitStack()
    diagnostic_phase = "persistence"
    try:
        job = db.get(PortraitImageGenerationJob, job_id)
        fields = _job_diagnostic_fields(job)
        if current_request_context() is not None:
            fields.pop("request_id")
        fields.update(segment_index=index, attempt_id=f"{fields['attempt_id']}-slot-{index}")
        contexts.enter_context(diagnostic_context(**fields))
        batch = db.query(PortraitCandidateBatch).filter_by(job_id=job_id).one()
        request = deepcopy(job.request_json)
        attempt = _attempt_identity(job)
        db.expire_all()
        if job.status != "running":
            return
        if not _origin_is_current(db, job):
            _supersede(db, job, batch)
            return
        slot = db.get(PortraitCandidateSlot, (batch.batch_id, index))
        if slot.status == "ready":
            return
        image = _saved_image(db, batch, slot)
        slot.status, slot.error_code = "running", None
        db.commit()
        emit_diagnostic("portrait_slot_started", phase="generation", outcome="running",
                        batch_id=batch.batch_id, slot_index=index)
        try:
            diagnostic_phase = "generation"
            if image is None:
                settings = request["character_settings"]
                if request.get("snapshot_version") == 2:
                    era, description = request["era"], request["description"]
                else:
                    # Version 1 put the entire settings JSON in description.
                    era, description = _candidate_visuals(settings, request.get("era", ""))
                image = image_service_factory(db).generate_character_candidate(
                    game_id=job.game_id,
                    name=request["name"],
                    description=description,
                    era=era,
                    character_settings=settings,
                    direction=DIRECTIONS[index],
                    batch_id=batch.batch_id,
                    slot_index=index,
                )
            asset = StoredImage.capture(image)
            image_id = asset.image_id
            diagnostic_phase = "persistence"
            _lock_game(db, job.game_id)
            db.refresh(job)
            if job.status != "running" or _attempt_identity(job) != attempt:
                db.rollback()
                return
            if not _origin_is_current(db, job):
                _supersede(db, job, batch)
                return
            image = asset.reload(db)
            if (
                image is None
                or image.game_id != batch.game_id
                or image.image_type != "character"
                or image.entity_key != "player_main"
            ):
                raise ValueError("invalid saved candidate")
            record_publication(image, request.get("save_branch"))
            image.is_active = True
            slot.status, slot.image_id, slot.error_code = "ready", image_id, None
            # Preserve an old game's usable portrait through a fresh batch.
            previous = selected_portrait(db, batch.game_id)
            set_default_portrait(db, batch.game_id, previous.image_id if previous else image_id)
            if job.image_id is None:
                job.image_id = image_id
            db.commit()
            emit_diagnostic("portrait_slot_finished", phase="persistence", outcome="succeeded",
                            batch_id=batch.batch_id, slot_index=index, asset_id=image_id, persisted=True)
        except Exception as error:
            emit_diagnostic("portrait_slot_finished", phase=diagnostic_phase, outcome="failed",
                            error=error, batch_id=batch.batch_id, slot_index=index,
                            error_code=_safe_failure(error)[0], persisted=False)
            db.rollback()
            db.refresh(job)
            if job.status != "running" or _attempt_identity(job) != attempt:
                return
            slot = db.get(PortraitCandidateSlot, (batch.batch_id, index))
            slot.status, slot.error_code = "failed", _safe_failure(error)[0]
            db.commit()
            logger.warning(
                "candidate slot failed job_id=%s slot=%s code=%s", job_id, index, slot.error_code
            )
    except Exception as error:
        emit_diagnostic("portrait_slot_crashed", phase=diagnostic_phase, outcome="failed",
                        error=error, job_id=job_id, slot_index=index, persisted=False)
        raise
    finally:
        try:
            db.close()
        finally:
            contexts.close()


def run_candidate_batch(
    job_id, *, session_factory=SessionLocal, image_service_factory=ImageService
):
    db = session_factory()
    contexts = ExitStack()
    attempt = None
    diagnostic_phase = "persistence"
    try:
        job = db.get(PortraitImageGenerationJob, job_id)
        if job is None:
            return
        fields = _job_diagnostic_fields(job, next_attempt=True)
        if current_request_context() is not None:
            fields["request_id"] = current_request_context().request_id
        contexts.enter_context(diagnostic_context(**fields))
        if not _claim_portrait_job(db, job):
            return
        attempt = _attempt_identity(job)
        batch = db.query(PortraitCandidateBatch).filter_by(job_id=job_id).one()
        emit_diagnostic("portrait_job_started", phase="generation", outcome="running",
                        batch_id=batch.batch_id, attempt=job.attempt_count)
        # Release the coordinator's transaction before slot writers start.
        db.rollback()
        # This dedicated pool avoids waiting inside the shared image pool for
        # child work queued behind other waiting batches.
        diagnostic_phase = "generation"
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="portrait-slot") as pool:
            futures = [
                pool.submit(
                    bind_current_context(
                        _run_candidate_slot,
                        job_id,
                        index,
                        session_factory=session_factory,
                        image_service_factory=image_service_factory,
                    )
                )
                for index in range(3)
            ]
            for future in futures:
                future.result()
        diagnostic_phase = "persistence"
        db.expire_all()
        job = db.get(PortraitImageGenerationJob, job_id)
        _lock_game(db, job.game_id)
        db.refresh(job)
        if _attempt_identity(job) != attempt:
            return
        batch = db.query(PortraitCandidateBatch).filter_by(job_id=job_id).one()
        if job.status != "running":
            stale = job.error_code == "story_origin_superseded"
            db.rollback()
            if stale:
                _discard_stale_candidate_images(db, batch, image_service_factory)
            return
        if not _origin_is_current(db, job):
            _supersede(db, job, batch)
            _discard_stale_candidate_images(db, batch, image_service_factory)
            return
        slots = db.query(PortraitCandidateSlot).filter_by(batch_id=batch.batch_id).all()
        completed = sum(s.status == "ready" for s in slots)
        job.status = "succeeded" if completed == 3 else "partial_failed" if completed else "failed"
        if completed < 3:
            job.error_code, job.error_message = (
                "image_generation_failed",
                "部分候选形象未完成" if completed else "这次未能生成人物形象",
            )
        batch.active_key = None
        outcome = job.status
        batch_id = batch.batch_id
        db.commit()
        emit_diagnostic("portrait_job_finished", phase="persistence", outcome=outcome,
                        batch_id=batch_id, count=completed, persisted=True)
    except Exception as error:
        _record_job_failure(db, job_id, error, phase=diagnostic_phase, attempt=attempt)
    finally:
        try:
            db.close()
        finally:
            contexts.close()
