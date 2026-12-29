"""Story voice reading API routes."""

from __future__ import annotations

import asyncio
from typing import Any, Optional


from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Response, status
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.types import Message, Receive, Scope, Send

from src.api.deps import get_current_user, get_session
from src.database.models import GeneratedVoiceAsset
from src.observability.diagnostics import emit_diagnostic
from src.api.schemas import (
    MessageResponse,
    StoryCastResponse,
    StoryCastUpdate,
    StoryVoiceReadingRequest,
    StoryVoiceReadingResponse,
    VoiceReadingJobResponse,
    VoiceReadingProgressRequest,
    VoiceReadingProgressResponse,
    VoiceReadingSettingsResponse,
    VoiceReadingSettingsUpdateRequest,
    VoicePreviewRequest,
    VoicePreviewResponse,
    VoiceUploadConsentRequest,
)
from src.services import story_cast, story_voice_design
from src.services.character_timbre import active_recipe
from src.services.minimax_config import build_minimax_config
from src.services.minimax_voice_catalog import canonical_voice_id
from src.services.story_tts_provider import generated_voice_file_path
from src.services.story_voice_reading import (
    StoryVoiceReadingService,
    build_deterministic_wav,
    legacy_timing_matches,
    paragraph_hash,
    split_story_paragraphs,
)
from src.services.story_voice_ready import watch_first_audio
from src.services.story_voice_repository import StoryVoiceReadingRepository
from src.services.story_voice_progress import ProgressStoreBusy, save_voice_progress
from src.services.story_voice_worker import submit_story_voice_job

router = APIRouter()


class _StandardRangeFileResponse(FileResponse):
    """Delegate file transport to Starlette while standardizing its 416 header."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_standard_unsatisfied_range(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 416:
                headers = list(message["headers"])
                for index, (name, value) in enumerate(headers):
                    if name.lower() == b"content-range" and value.startswith(b"*/"):
                        headers[index] = (name, b"bytes " + value)
                        message = {**message, "headers": headers}
                        break
            await send(message)

        await super().__call__(scope, receive, send_with_standard_unsatisfied_range)


def get_service(db: Session) -> StoryVoiceReadingService:
    return StoryVoiceReadingService(StoryVoiceReadingRepository(db))


@router.get("/settings", response_model=VoiceReadingSettingsResponse)
def get_voice_reading_settings(
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> VoiceReadingSettingsResponse:
    return get_service(db).get_settings(user_id)


@router.patch("/settings", response_model=VoiceReadingSettingsResponse)
def update_voice_reading_settings(
    request: VoiceReadingSettingsUpdateRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> VoiceReadingSettingsResponse:
    service = get_service(db)
    response = service.update_settings(
        user_id=user_id,
        selected_voice_color=request.selected_voice_color,
        auto_read_enabled=request.auto_read_enabled,
        selected_speed=request.selected_speed,
        speech_controls=request.speech_controls,
    )
    db.commit()
    return response


@router.get("/cast/{game_id}", response_model=StoryCastResponse)
def get_cast(
    game_id: int,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _, row = story_cast.owned(db, user_id, game_id)
    return story_cast.view(row, story_voice_design.allowance(db, user_id))


@router.patch("/cast/{game_id}", response_model=StoryCastResponse)
def update_cast(
    game_id: int,
    request: StoryCastUpdate,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    result = story_cast.edit(db, user_id, game_id, request)
    db.commit()
    return result


@router.post("/preview", response_model=VoicePreviewResponse)
def preview_voice(
    request: VoicePreviewRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> VoicePreviewResponse:
    service = get_service(db)
    rate = 1.0
    if request.actor_id:
        if request.game_id is None:
            raise HTTPException(422, "缺少故事编号")
        _, row = story_cast.owned(db, user_id, request.game_id)
        actor = row.actors.get(request.actor_id) if row else None
        if not row or not actor or not actor.get("sample"):
            raise HTTPException(404, "角色不存在")
        voice = canonical_voice_id(request.voice_id)
        pitch = story_cast.voice_pitch(row.actors, request.actor_id, voice)
        sound = None
        if not request.as_preset and voice == (actor.get("manual") or actor["voice"]):
            pitch = actor.get("active_pitch", pitch)
            sound = active_recipe(actor)
        profile = story_cast.PROFILES.get(voice)
        rate = min(1.03, max(0.97, profile.pace)) if profile else 1.0
        if sound and "pace" in sound:
            rate = sound["pace"]
        custom = None
        if sound and 0 < row.design_limit <= story_voice_design.allowance(db, user_id):
            custom = story_voice_design.selected(actor, sound["phase"], preview=True)
        controls = service.get_settings(user_id).speech_controls
        db.rollback()
        result = service.preview_voice(
            voice, actor["sample"], pitch=pitch, actor_blend=(sound or {}).get("blend"), rate=rate,
            speech_controls=controls, designed=custom,
        )
    elif request.speech_controls is not None:
        result = service.preview_voice(request.voice_id, speech_controls=request.speech_controls)
    else:
        result = service.preview_voice(request.voice_id)
    # Preview bytes can be cached physically, but each listener gets an owned
    # asset record so the same authenticated audio route serves all playback.
    existing = db.query(GeneratedVoiceAsset).filter_by(
        user_id=user_id, storage_path=result["audio_url"], status="ready"
    ).first()
    if existing is None:
        metadata = service.provider.metadata()
        StoryVoiceReadingRepository(db).create_asset(
            user_id=user_id, context={"source_type": "voice_preview", "text_hash": "preview:" + result["voice_id"]},
            voice_id=result["voice_id"], speed=rate, provider=metadata.provider, model=metadata.model,
            storage_path=result["audio_url"], duration_ms=result["duration_ms"], status="ready",
        )
        db.commit()
    return VoicePreviewResponse(**result)


@router.post("/history-cast-cache", response_model=StoryVoiceReadingResponse)
def lookup_history_cast(
    request: StoryVoiceReadingRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> StoryVoiceReadingResponse:
    """Look up recorded history without creating a job or committing cast changes."""
    return get_service(db).lookup_history_cast(user_id, request)


@router.post("/current-cache", response_model=StoryVoiceReadingResponse)
def lookup_current_recording(
    request: StoryVoiceReadingRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> StoryVoiceReadingResponse:
    """Read only. The save may be revised before the daily event is confirmed."""
    response = get_service(db).lookup_current_recording(user_id, request)
    return _attach_progress(db, user_id, request, response)


@router.post("/read", response_model=StoryVoiceReadingResponse)
def request_story_reading(
    request: StoryVoiceReadingRequest,
    background_tasks: BackgroundTasks,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> StoryVoiceReadingResponse:
    job_id: Optional[int] = None
    try:
        response = get_service(db).request_reading(user_id, request)
        job_id = response.job_id
        db.commit()
    except Exception as error:
        # Log independently of the failed transaction. A generated ID alone
        # must never be reported as a durably enqueued task.
        emit_diagnostic(
            "voice_job_enqueue_failed", phase="enqueue", outcome="failure", error=error,
            user_id=user_id, game_id=request.context.game_id, job_id=job_id,
            job_type="voice", persisted=False,
        )
        try:
            db.rollback()
        except Exception as rollback_error:
            emit_diagnostic(
                "voice_job_enqueue_rollback_failed", phase="rollback", outcome="failure",
                error=rollback_error, user_id=user_id, game_id=request.context.game_id,
                job_id=job_id, job_type="voice", persisted=False,
            )
        raise
    # Keep the originating HTTP request/operation identity here. The worker
    # uses a stable voice:<job_id> operation after restart; job_id joins both.
    emit_diagnostic(
        "voice_job_enqueued", phase="enqueue", outcome="success", user_id=user_id,
        game_id=request.context.game_id, job_id=response.job_id, job_type="voice",
        status=response.status, persisted=True,
    )
    if response.status == "queued":
        background_tasks.add_task(process_story_voice_job, user_id, response.job_id)
    return _attach_progress(db, user_id, request, response)


def _attach_progress(
    db: Session, user_id: int, request: StoryVoiceReadingRequest, response: StoryVoiceReadingResponse,
) -> StoryVoiceReadingResponse:
    if request.include_progress:
        # A deduplicated recording may have originated in a different save or
        # speculative branch. Resolve progress against this request, never the job.
        context = request.context
        suffix = "" if request.cast_revision is None else f"-cast-{request.cast_revision}"
        layout = paragraph_hash(split_story_paragraphs(context.text))
        try:
            response.progress = _find_progress(
                db, user_id, context.game_id, context.day_index or 0,
                layout + suffix, request.voice_id, request.speed, context.text_hash + suffix,
            )
        except SQLAlchemyError as error:
            # Bookmark storage must not prevent playback or dispatch.
            db.rollback()
            emit_diagnostic("voice_progress_unavailable", phase="resume", outcome="failure",
                            error=error, user_id=user_id, game_id=context.game_id, job_id=response.job_id)
    return response


def process_story_voice_job(user_id: int, job_id: int) -> None:
    # Admission is bounded by the voice worker; excess queued work is durable
    # and discovered by its recovery scanner rather than a growing Future queue.
    submit_story_voice_job(user_id, job_id)


@router.get("/jobs/{job_id}", response_model=VoiceReadingJobResponse)
async def get_voice_reading_job(
    job_id: int,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
    prefer: Optional[str] = Header(default=None),
) -> VoiceReadingJobResponse:
    def snapshot() -> VoiceReadingJobResponse:
        try:
            return get_service(db).get_job(user_id, job_id)
        finally:
            # Never hold a pool connection or stale transaction while waiting.
            db.rollback()

    if prefer != "wait=1":
        return await run_in_threadpool(snapshot)
    with watch_first_audio(user_id, job_id) as ready:
        job = await run_in_threadpool(snapshot)
        if job.status not in {"queued", "processing"} or (job.segments and job.segments[0].audio_url):
            return job
        try:
            await asyncio.wait_for(ready.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            # Another process can own this job. The next poll rechecks the DB.
            return job
        return await run_in_threadpool(snapshot)


def _progress_response(progress: object) -> VoiceReadingProgressResponse:
    return VoiceReadingProgressResponse(
        game_id=int(getattr(progress, "game_id")),
        day_index=int(getattr(progress, "day_index")),
        story_date=(
            str(getattr(progress, "story_date"))
            if getattr(progress, "story_date") is not None
            else None
        ),
        text_hash=str(getattr(progress, "text_hash")),
        voice_id=str(getattr(progress, "voice_id")),
        speed=float(getattr(progress, "speed")),
        paragraph_index=int(getattr(progress, "paragraph_index")),
        position_ms=int(getattr(progress, "position_ms")),
        completed=bool(getattr(progress, "completed")),
        updated_at=(
            getattr(progress, "updated_at").isoformat()
            if getattr(progress, "updated_at") is not None
            else None
        ),
    )


@router.get("/progress", response_model=VoiceReadingProgressResponse)
def get_voice_reading_progress(
    game_id: int,
    day_index: int,
    text_hash: str,
    voice_id: str,
    speed: float = 1.0,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
    legacy_text_hash: Optional[str] = None,
) -> VoiceReadingProgressResponse:
    progress = _find_progress(db, user_id, game_id, day_index, text_hash, voice_id, speed, legacy_text_hash)
    if progress is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Progress not found")
    return progress


def _find_progress(
    db: Session, user_id: int, game_id: int, day_index: int, text_hash: str,
    voice_id: str, speed: float, legacy_text_hash: Optional[str],
) -> Optional[VoiceReadingProgressResponse]:
    repository = StoryVoiceReadingRepository(db)
    progress = repository.get_progress(user_id, game_id, day_index, text_hash, voice_id, speed)
    if progress is None and legacy_text_hash and legacy_text_hash != text_hash:
        # Older clients flattened all whitespace. Resume only if the old audio
        # identifies one unambiguous paragraph layout with the same cast.
        layout, *cast = text_hash.split("-cast-", 1)
        checksum, *old_cast = legacy_text_hash.split("-cast-", 1)
        prior = repository.get_progress(
            user_id, game_id, day_index, legacy_text_hash, voice_id, speed
        )
        if prior is not None and cast == old_cast:
            jobs = repository.prior_jobs_for_progress(prior, checksum)
            if jobs and all(
                paragraph_hash([str(segment.text_content) for segment in job.segments]) == layout
                for job in jobs
            ):
                # A matching paragraph is safe even when its old recording ran
                # at a different tempo. Never skip words or change the old row.
                exact = all(legacy_timing_matches(job, layout) for job in jobs)
                response = _progress_response(prior)
                return response.model_copy(update={
                    "text_hash": text_hash,
                    "position_ms": response.position_ms if exact else 0,
                })
    return _progress_response(progress) if progress is not None else None


@router.patch("/progress", response_model=VoiceReadingProgressResponse)
def update_voice_reading_progress(
    request: VoiceReadingProgressRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> VoiceReadingProgressResponse:
    try:
        progress = save_voice_progress(
            db,
            user_id=user_id,
            game_id=request.game_id,
            day_index=request.day_index,
            story_date=request.story_date,
            text_hash=request.text_hash,
            voice_id=request.voice_id,
            speed=request.speed,
            paragraph_index=request.paragraph_index,
            position_ms=request.position_ms,
            completed=request.completed,
        )
    except ProgressStoreBusy as error:
        emit_diagnostic("voice_progress", phase="persistence", outcome="failure", error=error,
                        user_id=user_id, game_id=request.game_id, error_code="progress_store_busy", retryable=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "progress_store_busy", "message": "Progress will be retried"},
            headers={"Retry-After": "1"},
        ) from error
    return _progress_response(progress)


@router.get("/audio/{file_name}")
def get_voice_reading_audio(
    file_name: str, user_id: int = Depends(get_current_user), db: Session = Depends(get_session)
) -> Response:
    storage_path = f"/api/voice-reading/audio/{file_name}"
    owned = db.query(GeneratedVoiceAsset).filter_by(
        user_id=user_id, storage_path=storage_path, status="ready"
    ).first()
    if owned is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    if not (file_name.endswith(".wav") or file_name.endswith(".mp3")):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    generated_audio_path = generated_voice_file_path(file_name)
    if generated_audio_path is not None:
        media_type = "audio/mpeg" if file_name.endswith(".mp3") else "audio/wav"
        return _StandardRangeFileResponse(
            path=generated_audio_path,
            media_type=media_type,
            headers={"Cache-Control": "private, no-store", "Vary": "Cookie, Authorization"},
        )
    if not build_minimax_config().local_audio_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    if not file_name.endswith(".wav"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    stem = file_name[:-4]
    marker = "-"
    if marker not in stem:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    text_hash, voice_id = stem.rsplit(marker, 1)
    if not text_hash or not voice_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    # This synchronous route runs in FastAPI's thread pool, keeping database
    # reads and deterministic fixture synthesis off the ASGI event loop.
    wav_content = build_deterministic_wav(text_hash, voice_id)
    return Response(
        content=wav_content,
        media_type="audio/wav",
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie, Authorization"},
    )


@router.post("/upload-consent", response_model=MessageResponse)
async def upload_voice_consent(
    request: VoiceUploadConsentRequest,
    user_id: int = Depends(get_current_user),
) -> MessageResponse:
    if not request.consent_confirmed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error_code": "voice_consent_required",
                "message": "Voice upload requires explicit consent",
                "field": "consent_confirmed",
            },
        )
    return MessageResponse(
        message="Custom voice upload is gated for future provider setup",
        success=True,
        data={"user_id": user_id, "sample_name": request.sample_name},
    )
