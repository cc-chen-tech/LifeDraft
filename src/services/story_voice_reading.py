"""Story voice reading service and deterministic local TTS provider."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from functools import partial
from time import monotonic
from typing import Any, Callable, Dict, Optional
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError

from config.feature_flags import get_feature
from src.api.schemas import (
    ReadingContext,
    StoryVoiceReadingRequest,
    StoryVoiceReadingResponse,
    VoiceReadingJobResponse,
    VoiceReadingSegmentResponse,
    VoiceReadingSettingsResponse,
)
from src.observability.diagnostics import diagnostic_context, emit_diagnostic
from src.database.models import VOICE_ASSET_VERSION, VoiceReadingJob
from src.services.minimax_config import build_minimax_config
from src.services.story_voice_design import VoiceDesigner
from src.ai.narration_plan import (
    NarrationPlanGenerator,
    NarrationPlanValidationError,
    build_legacy_narration_plan,
    narration_plan_retry_instruction,
    parse_narration_plan,
)
from src.services.minimax_voice_catalog import (
    canonical_voice_id,
    is_supported_voice,
    is_story_voice_supported,
    normalize_story_voice_id,
    preview_text_for_voice,
    voice_options,
)
from src.services import story_cast
from src.services.narration_controls import SpeechControls, audio_key, effective_controls
from src.services.story_cast_render import render_plan, render_scene, resolve_cast, supports_cast, synthesize_role
from src.services.story_voice_ready import signal_first_audio
from src.services.story_sleep import sleep_mode_available
from src.services.story_voice_repository import StoryVoiceReadingRepository
from src.services.story_tts_provider import (
    DeterministicTTSProvider,
    GeneratedSpeech,
    ParagraphCue,
    StoryTTSProvider,
    TTSSynthesisCancelled,
    WordCues,
    build_deterministic_wav,
    build_story_tts_provider,
    validated_word_cues,
)

__all__ = [
    "DeterministicTTSProvider",
    "ReadingContextValidator",
    "StoryVoiceReadingService",
    "build_deterministic_wav",
    "media_type_for_voice_asset",
    "normalize_text_hash",
    "paragraph_hash",
    "legacy_timing_matches",
    "split_story_paragraphs",
]

AVAILABLE_VOICES = ["warm_female", "calm_male", "clear_neutral"]

logger = logging.getLogger(__name__)


class ReadingContextValidator:
    """Validate reading context without falling back to latest game state."""

    def validate(
        self,
        context: ReadingContext,
        *,
        allow_recommended_prefetch: bool = False,
    ) -> Dict[str, Any]:
        source_type = context.source_type
        if source_type not in {"current_story", "history_round", "recommended_prefetch"}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "unsupported_source_type",
                    "message": "This story source cannot be narrated",
                    "field": "source_type",
                },
            )
        if source_type == "recommended_prefetch" and not allow_recommended_prefetch:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "internal_source_only",
                    "message": "Recommended prefetch narration is internal only",
                    "field": "source_type",
                },
            )
        if source_type in {"current_story", "history_round", "recommended_prefetch"}:
            missing = [
                field
                for field, value in (
                    ("week", context.week),
                    ("round_number", context.round_number),
                    ("stage", context.stage),
                )
                if value is None
            ]
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={
                        "error_code": "missing_context_identity",
                        "message": "Story reading context is missing round identity",
                        "field": ",".join(missing),
                    },
                )

        normalized_hash = normalize_text_hash(context.text)
        if context.text_hash != normalized_hash:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "text_hash_mismatch",
                    "message": "Reading text hash does not match text",
                    "field": "text_hash",
                },
            )
        return context.model_dump()


class StoryVoiceReadingService:
    """Application service for settings, reading requests, and job recovery."""

    def __init__(
        self,
        repository: StoryVoiceReadingRepository,
        provider: Optional[StoryTTSProvider] = None,
        validator: Optional[ReadingContextValidator] = None,
    ) -> None:
        self.repository = repository
        self.provider = provider or build_story_tts_provider()
        self.validator = validator or ReadingContextValidator()

    def get_settings(self, user_id: int) -> VoiceReadingSettingsResponse:
        settings = self.repository.get_settings(user_id)
        provider_metadata = self.provider.metadata()
        catalog = voice_options()
        selected_voice = normalize_story_voice_id(
            str(settings.selected_voice_color)
            if settings is not None and settings.selected_voice_color is not None
            else None
        )
        return VoiceReadingSettingsResponse(
            sleep_mode_available=sleep_mode_available(self.repository.db, user_id),
            speech_controls=SpeechControls.model_validate(settings.speech_controls if settings and isinstance(settings.speech_controls, dict) else {}),
            member_required=False,
            enabled=True,
            available_voice_colors=[voice["voice_id"] for voice in catalog],
            selected_voice_color=selected_voice,
            uploaded_voice_available=False,
            auto_read_enabled=(
                bool(settings.auto_read_enabled)
                if settings is not None
                else story_auto_read_default_enabled()
            ),
            selected_speed=(
                float(settings.selected_speed)
                if settings is not None and settings.selected_speed is not None
                else 1.0
            ),
            tts_provider=provider_metadata.provider,
            tts_model=provider_metadata.model,
            tts_provider_available=provider_metadata.available,
            backend_audio_enabled=provider_metadata.backend_audio_enabled,
            playback_mode=("audio" if provider_metadata.backend_audio_enabled else "unavailable"),
            voice_catalog=catalog,
        )

    def update_settings(
        self,
        user_id: int,
        selected_voice_color: Optional[str],
        auto_read_enabled: Optional[bool],
        selected_speed: Optional[float] = None,
        speech_controls: Optional[SpeechControls] = None,
    ) -> VoiceReadingSettingsResponse:
        if selected_voice_color is not None and not is_story_voice_supported(selected_voice_color):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "unsupported_voice",
                    "message": "Selected voice is not available",
                    "field": "selected_voice_color",
                },
            )
        canonical_voice = (
            canonical_voice_id(selected_voice_color) if selected_voice_color is not None else None
        )
        self.repository.upsert_settings(
            user_id, canonical_voice, auto_read_enabled, selected_speed,
            speech_controls.model_dump() if speech_controls is not None else None,
        )
        return self.get_settings(user_id)

    def preview_voice(
        self, voice_id: str, sample: Optional[str] = None, *, pitch: int = 0,
        speech_controls: Optional[SpeechControls] = None,
        actor_blend: Optional[Dict[str, Any]] = None, rate: float = 1.0,
        designed: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate/cache a short preview without creating a reading job."""
        if not is_story_voice_supported(voice_id):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "unsupported_voice",
                    "message": "Selected voice is not available",
                    "field": "voice_id",
                },
            )
        canonical_voice = canonical_voice_id(voice_id)
        provider = self.provider
        metadata = provider.metadata()
        if not metadata.backend_audio_enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "tts_provider_unavailable",
                    "message": "High-quality narration is temporarily unavailable",
                },
            )
        text = sample or (speech_controls.sample() if speech_controls else preview_text_for_voice(canonical_voice))
        controls = effective_controls(
            speech_controls.model_dump() if speech_controls else None, text, canonical_voice, narrator=not sample,
        )
        context = {
            "source_type": "voice_preview",
            "game_id": 0,
            "text": text,
            "text_hash": story_cast.fingerprint([text, pitch]) if pitch else normalize_text_hash(text),
            "pitch": pitch,
            "paragraphs": [text],
        }
        if actor_blend:
            controls.update(actor_blend)
        if sample and (controls or rate != 1):
            context["text_hash"] = story_cast.fingerprint([text, pitch, controls, rate])
        if controls:
            context["speech_controls"] = controls
        if (designed or actor_blend) and sample and supports_cast(provider):
            if designed:
                context["designed"] = designed
            if actor_blend:
                context["character_blend"] = True
            speech = synthesize_role(provider, context, canonical_voice, rate)
        else:
            synthesize_scene = getattr(provider, "synthesize_scene", None)
            speech = (
                synthesize_scene(context, canonical_voice, rate)
                if callable(synthesize_scene)
                else provider.synthesize(context, canonical_voice, rate)
            )
        if speech.playback_mode != "audio" or not speech.storage_path or speech.duration_ms is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error_code": "preview_generation_failed",
                    "message": "Voice preview could not be generated",
                },
            )
        return {
            "voice_id": canonical_voice,
            "audio_url": speech.storage_path,
            "media_type": speech.media_type or media_type_for_voice_asset(speech.storage_path),
            "duration_ms": int(speech.duration_ms),
        }

    def request_reading(
        self,
        user_id: int,
        request: StoryVoiceReadingRequest,
    ) -> StoryVoiceReadingResponse:
        return self._request_reading(
            user_id,
            request,
            allow_recommended_prefetch=False,
        )

    def lookup_current_recording(
        self, user_id: int, request: StoryVoiceReadingRequest
    ) -> StoryVoiceReadingResponse:
        if request.context.source_type != "current_story":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Expected a daily story")
        return self._request_reading(
            user_id, request, allow_recommended_prefetch=False, lookup_only=True
        )

    def lookup_history_cast(
        self, user_id: int, request: StoryVoiceReadingRequest
    ) -> StoryVoiceReadingResponse:
        if request.context.source_type != "history_round" or request.cast_revision is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Expected a history cast")
        return self._request_reading(
            user_id, request, allow_recommended_prefetch=False, lookup_only=True
        )

    def request_recommended_prefetch(
        self,
        user_id: int,
        request: StoryVoiceReadingRequest,
        projected: Optional[Dict[str, Any]] = None,
    ) -> StoryVoiceReadingResponse:
        """Internal-only path for speculative narration generation."""

        return self._request_reading(
            user_id,
            request,
            allow_recommended_prefetch=True,
            projected=projected,
        )

    def _request_reading(
        self,
        user_id: int,
        request: StoryVoiceReadingRequest,
        *,
        allow_recommended_prefetch: bool,
        projected: Optional[Dict[str, Any]] = None,
        lookup_only: bool = False,
    ) -> StoryVoiceReadingResponse:
        if not is_supported_voice(request.voice_id):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error_code": "unsupported_voice",
                    "message": "Selected voice is not available",
                    "field": "voice_id",
                },
            )
        context = self.validator.validate(
            request.context,
            allow_recommended_prefetch=allow_recommended_prefetch,
        )
        provider = self.provider
        provider_metadata = provider.metadata()
        paragraphs = split_story_paragraphs(str(context["text"]))
        if context.get("narration_plan") is not None:
            try:
                validated_plan = parse_narration_plan(
                    context["narration_plan"], paragraph_count=len(paragraphs)
                )
            except NarrationPlanValidationError as error:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={
                        "error_code": "narration_plan_invalid",
                        "message": narration_plan_retry_instruction(error),
                        "field": "narration_plan",
                        "validation_errors": list(error.errors),
                    },
                ) from error
            context["narration_plan"] = {
                "segments": [
                    {
                        "paragraph_index": item.paragraph_index,
                        "emotion": item.emotion,
                        "speed": item.speed,
                        "pause_after_ms": item.pause_after_ms,
                        "vocal_cue": item.vocal_cue,
                    }
                    for item in validated_plan.segments
                ],
                "source": "request",
            }
        setting = self.repository.get_settings(user_id)
        controls = effective_controls(
            getattr(setting, "speech_controls", None), context["text"], request.voice_id,
        )
        if controls:
            context["speech_controls"] = controls
        cast_identity = []
        if request.cast_revision is not None:
            story_cast.prepare(
                self.repository.db, user_id, context, paragraphs, request.voice_id,
                projected=projected, revision=request.cast_revision, lookup_only=lookup_only,
            )
            cast_identity = ["cast-v5", context["cast_scope"], story_cast.fingerprint(
                [context["cast_plan"], context.get("narration_plan")]
            )]
            if context.get("design_request"):
                cast_identity.append(story_cast.fingerprint(context["design_request"]))
        # The public checksum intentionally ignores whitespace. The audio
        # timeline cannot: moving a paragraph changes both cue times and seeking.
        layout = paragraph_hash(paragraphs)
        identity = [
            str(user_id), str(context["text_hash"]), request.voice_id,
            str(request.speed), provider_metadata.provider, provider_metadata.model,
            f"asset-v{VOICE_ASSET_VERSION}", *cast_identity,
        ]
        render_key = layout if cast_identity else _solo_audio_key(
            provider, layout, request.speed, context.get("narration_plan")
        )
        if controls:
            identity.append(audio_key("", controls))
        dedupe_key = normalize_text_hash(":".join([*identity, render_key]))
        job = self.repository.find_job_by_dedupe_key(dedupe_key)
        if job is None and render_key == layout:
            legacy = self.repository.find_job_by_dedupe_key(normalize_text_hash(":".join(identity)))
            if legacy is not None and paragraph_hash(
                [str(segment.text_content) for segment in legacy.segments]
            ) == layout:
                prior_plan = legacy.context_json.get("narration_plan")
                if cast_identity or _solo_audio_key(provider, layout, request.speed, prior_plan) == layout:
                    job = legacy
        if lookup_only:
            # Stop before creation, retries, asset invalidation or publishing
            # samples. Only a pending daily transition may warm a recommendation.
            # Its cast is still published by the confirmed foreground read.
            if (
                job is None
                or job.user_id != user_id
                or job.status != "ready"
                or (context["source_type"] == "history_round"
                    and job.context_json.get("source_type") == "recommended_prefetch")
                or job.asset is None
                or job.asset.status != "ready"
                or not self._is_valid_cached_asset(job.asset)
            ):
                raise HTTPException(404, "Recording unavailable")
            return self._reading_response(job, provider_metadata.provider, provider_metadata.model)
        if job is None:
            try:
                job = self.repository.create_chapter_job(
                    user_id=user_id,
                    context=context,
                    voice_id=request.voice_id,
                    speed=request.speed,
                    dedupe_key=dedupe_key,
                    paragraphs=paragraphs,
                )
            except IntegrityError:
                # Another request created the same chapter between our lookup
                # and insert. Roll back only this request transaction and reuse
                # the committed winner instead of surfacing a duplicate error.
                self.repository.db.rollback()
                job = self.repository.find_job_by_dedupe_key(dedupe_key)
                if job is None:
                    raise
        elif cast_identity and str(job.status) == "ready" and (
            job.asset is None or str(job.asset.status) != "ready" or not self._is_valid_cached_asset(job.asset)
        ):
            # A completed chapter may have been evicted since the last read.
            # Do not return its dead URL while the worker rebuilds it.
            if job.asset is not None:
                self.repository.invalidate_asset(job.asset, "Cached cast chapter unavailable")
            job.asset = None
            for segment in job.segments:
                segment.asset = None
                segment.status = "queued"
                segment.start_ms = segment.end_ms = None
            self.repository.mark_job_queued_for_retry(job)
        elif str(job.status) == "failed":
            self.repository.mark_job_queued_for_retry(job)
        elif str(job.status) == "processing":
            if request.force_retry:
                self.repository.force_requeue_processing_job(user_id, int(job.job_id))
            else:
                self.repository.requeue_stale_processing_job(user_id, int(job.job_id))
            job = self.repository.get_job(int(job.job_id), user_id)
            if job is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        if cast_identity and not allow_recommended_prefetch:
            resolved = job.context_json.get("cast_plan")
            if resolved and resolved.get("resolved"):
                story_cast.publish_samples(self.repository.db, dict(job.context_json))
        if not provider_metadata.backend_audio_enabled:
            setattr(job, "status", "failed")
            setattr(job, "error_code", "tts_provider_unavailable")
            setattr(
                job,
                "error_message",
                "High-quality narration is temporarily unavailable",
            )
            for segment in job.segments:
                if segment.status == "ready":
                    continue
                segment.status = "failed"
                segment.error_code = "tts_provider_unavailable"
                segment.error_message = job.error_message
            self.repository.db.flush()
        return self._reading_response(job, provider_metadata.provider, provider_metadata.model)

    def process_job(
        self, user_id: int, job_id: int, *, should_stop: Optional[Callable[[], bool]] = None
    ) -> VoiceReadingJobResponse:
        """Rebuild durable identity even when invoked outside an HTTP request."""
        attempt_id = uuid4().hex
        with diagnostic_context(user_id=user_id, job_id=job_id, job_type="voice",
                                operation_id=f"voice:{job_id}", request_id=f"voice:{job_id}:{attempt_id}",
                                attempt_id=attempt_id, feature="tts", operation="voice_generation"):
            job = self.repository.get_job(job_id, user_id)
            context = dict(job.context_json) if job is not None else {}
            with diagnostic_context(game_id=context.get("game_id")):
                result = self._process_job(user_id, job_id, should_stop=should_stop)
                if result.status in {"ready", "failed"}:
                    signal_first_audio(user_id, job_id)
                return result

    def _process_job(
        self, user_id: int, job_id: int, *, should_stop: Optional[Callable[[], bool]] = None
    ) -> VoiceReadingJobResponse:
        """Synthesize from committed snapshots, fencing every database write."""
        job = self.repository.get_job(job_id, user_id)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        if should_stop is not None and should_stop():
            return self.get_job(user_id, job_id)
        claimed_token = self.repository.claim_queued_job_for_processing_with_token(user_id, job_id)
        if claimed_token is None:
            return self.get_job(user_id, job_id)
        lease_token = claimed_token
        last_renewal = monotonic()
        reported_progress = False
        metadata = self.provider.metadata()
        active_index: Optional[int] = None
        phase = "narration_plan"
        emit_diagnostic("voice_job", phase="execution", outcome="started")

        def commit(**changes: Any) -> None:
            nonlocal lease_token, phase, last_renewal
            checkpoint()
            try:
                token = self.repository.commit_processing_changes(
                    user_id, job_id, lease_token, **changes
                )
            except Exception:
                phase = "persistence"
                raise
            if token is None:
                raise RuntimeError("voice reading processing lease was replaced")
            lease_token = token
            last_renewal = monotonic()

        def checkpoint() -> None:
            if should_stop is not None and should_stop():
                raise TTSSynthesisCancelled("voice worker is stopping")

        def progress() -> None:
            # Publish the first provider heartbeat immediately. FFmpeg may
            # report many more per clip; always check shutdown on those.
            nonlocal phase, reported_progress
            checkpoint()
            if not reported_progress or monotonic() - last_renewal >= 5:
                active_phase = phase
                self.repository.retry_locked_write(commit, checkpoint)
                phase = active_phase
                reported_progress = True

        def start_segment(index: int) -> bool:
            current = self.repository.get_job(job_id, user_id)
            if current is None:
                raise RuntimeError("voice reading job disappeared during processing")
            segment = current.segments[index]
            segment.asset = None
            segment.start_ms = segment.end_ms = None
            segment.status = "processing"
            segment.error_code = segment.error_message = None
            demanded = current.context_json.get("source_type") == "recommended_prefetch" and (
                self.repository.prefetch_requested(user_id, job_id)
            )
            commit()
            return bool(demanded)

        def persist_audio(
            audio: GeneratedSpeech, context: Dict[str, Any], rate: float, index: Optional[int] = None
        ) -> int:
            # Capture the rendered audio outside the retry. After rollback
            # both the INSERT and the attachment must run again together.
            def write() -> int:
                if audio.storage_path is None or audio.duration_ms is None:
                    raise RuntimeError("missing rendered audio")
                asset = self.repository.create_asset(
                    user_id=user_id, context=context, voice_id=voice_id, speed=rate,
                    provider=audio.provider, model=audio.model,
                    storage_path=audio.storage_path, duration_ms=audio.duration_ms,
                    status="ready",
                )
                asset_id = int(asset.asset_id)
                current = self.repository.get_job(job_id, user_id)
                if current is None:
                    raise RuntimeError("voice reading job disappeared during processing")
                if index is None:
                    self._attach_ready_asset(current, asset, audio.paragraph_cues)
                    commit(primary_asset_id=asset_id, terminal_status="ready")
                else:
                    segment = current.segments[index]
                    segment.asset = asset
                    segment.start_ms, segment.end_ms = 0, int(audio.duration_ms)
                    segment.status = "ready"
                    segment.error_code = segment.error_message = None
                    commit()
                return asset_id

            return self.repository.retry_locked_write(write, checkpoint)

        try:
            checkpoint()
            job = self.repository.get_job(job_id, user_id)
            if job is None:
                raise RuntimeError("voice reading job disappeared during processing")
            chapter_context = dict(job.context_json)
            paragraphs = [str(segment.text_content) for segment in job.segments]
            chapter_context["paragraphs"] = paragraphs
            voice_id, speed = str(job.voice_id), float(job.speed)
            # Keep compatibility with single-scene assets in the DB. The assembler
            # also caches files by name, so a chapter merged down to one scene
            # still needs a distinct path from a pre-upgrade multi-scene chapter.
            assembly_hash = paragraph_hash(paragraphs)
            text_hash = str(job.text_hash) if len(paragraphs) == 1 else assembly_hash
            if chapter_context.get("narration_plan") is None:
                plan = build_legacy_narration_plan(paragraphs)
                metrics = self._narration_metrics(
                    source="deterministic-fallback", fallback_reason="playback_no_stored_plan"
                )
            else:
                plan, metrics = self._ensure_narration_plan_with_metrics(
                    chapter_context, paragraphs
                )
            chapter_context["narration_plan"] = plan
            chapter_context["narration_plan_metrics"] = metrics
            self._log_narration_plan_decision(job_id, metrics)
            cast_scenes = None
            cast_provider = None
            designer = None
            if chapter_context.get("cast_plan"):
                self.repository.db.rollback()
                if not supports_cast(self.provider):
                    raise RuntimeError("Provider does not support multiple speakers")
                cast_provider = self.provider
                resolve_cast(chapter_context)
                story_cast.publish_samples(self.repository.db, chapter_context)
                designs = None
                if chapter_context.get("design_request"):
                    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider
                    if isinstance(self.provider, MiniMaxTTSProvider):
                        commit(context_json=chapter_context)
                        designer = VoiceDesigner(
                            self.repository.db, user_id, chapter_context, self.provider.config, commit,
                        )
                        designs = designer.provision()
                cast_scenes, text_hash = render_plan(chapter_context, voice_id, speed, designs)
                assembly_hash = text_hash
            else:
                render_key = _solo_audio_key(self.provider, assembly_hash, speed, plan)
                if render_key != assembly_hash:
                    assembly_hash = text_hash = render_key
                if len(paragraphs) > 1 and plan.get("source") == "deterministic-fallback":
                    # Existing jobs keep their recorded cues. New assemblies must
                    # not reuse a file with a different amount of baked-in silence.
                    assembly_hash = story_cast.fingerprint(["solo-assembly-v1", assembly_hash, plan["segments"]])
            controls = chapter_context.get("speech_controls")
            text_hash = audio_key(text_hash, controls)
            assembly_hash = audio_key(assembly_hash, controls)
            # JSON and heartbeat update share the exact lease comparison. Never
            # flush a job mutation that changes updated_at before this check.
            commit(context_json=chapter_context)
            phase = "synthesis"

            cached_asset, cached_cues = self._find_reusable_asset_with_cues(
                user_id=user_id,
                text_hash=text_hash,
                voice_id=voice_id,
                speed=speed,
                provider=metadata.provider,
                model=metadata.model,
                paragraph_count=len(paragraphs),
            )
            if cached_asset is not None and cached_cues is not None:
                job = self.repository.get_job(job_id, user_id)
                if job is None:
                    raise RuntimeError("voice reading job disappeared during processing")
                self._attach_ready_asset(job, cached_asset, cached_cues)
                commit(primary_asset_id=int(cached_asset.asset_id), terminal_status="ready")
                emit_diagnostic("voice_job", phase="delivery", outcome="success", asset_id=int(cached_asset.asset_id), persisted=True, reason="cache_hit")
                return self.get_job(user_id, job_id)
            # Asset invalidation, if any, must commit with the lease before I/O.
            commit()
            if not metadata.backend_audio_enabled:
                raise RuntimeError("High-quality narration is temporarily unavailable")

            synthesize_scene = getattr(self.provider, "synthesize_scene", None)
            if callable(synthesize_scene):
                for index, paragraph in enumerate(paragraphs):
                    checkpoint()
                    job = self.repository.get_job(job_id, user_id)
                    if job is None:
                        raise RuntimeError("voice reading job disappeared during processing")
                    segment = job.segments[index]
                    scene_context = dict(chapter_context)
                    scene_context.update(
                        text=paragraph,
                        text_hash=assembly_hash if len(paragraphs) == 1 else str(segment.text_hash),
                        paragraphs=[paragraph],
                    )
                    entries = plan.get("segments", [])
                    scene_speed = speed
                    if index < len(entries) and isinstance(entries[index], dict):
                        scene_context.update(entries[index])
                        if isinstance(entries[index].get("speed"), (int, float)):
                            # The final MP3 joins clips without changing their tempo.
                            rate = float(entries[index]["speed"])
                            scene_speed = max(0.5, min(2.0, speed * rate))
                    if cast_scenes:
                        scene_context.pop("cast_plan", None)
                        scene_context["text_hash"] = story_cast.fingerprint(
                            ["cast-paragraph-v5", cast_scenes[index]]
                        )
                        scene_speed = speed
                    else:
                        scene_context["speed"] = scene_speed
                        # The provider writes the trailing silence into the file.
                        # Even a default plan pauses between identical paragraphs
                        # but omits that pause after the last one.
                        scene_context["text_hash"] = story_cast.fingerprint([
                            "solo-scene-v3", str(segment.text_hash),
                            scene_context.get("emotion"), scene_context.get("vocal_cue"),
                            int(scene_context.get("pause_after_ms") or 0),
                        ])
                    if controls:
                        scene_controls = effective_controls(controls, paragraph, voice_id)
                        scene_context["speech_controls"] = scene_controls
                        scene_context["text_hash"] = audio_key(str(scene_context["text_hash"]), scene_controls)
                    asset = segment.asset
                    if (
                        str(segment.status) == "ready"
                        and asset is not None
                        and str(asset.status) == "ready"
                        and int(asset.user_id) == user_id
                        and str(asset.text_hash) == str(scene_context["text_hash"])
                        and float(asset.speed) == scene_speed
                        and str(asset.voice_id) == voice_id
                        and str(asset.provider) == metadata.provider
                        and str(asset.model) == metadata.model
                        and int(asset.asset_version) == VOICE_ASSET_VERSION
                        and self._is_valid_cached_asset(asset)
                    ):
                        self.repository.db.rollback()
                        emit_diagnostic("voice_stage", phase="synthesis", outcome="success", segment_index=index, reason="cache_hit")
                        continue
                    active_index = index
                    phase = "persistence"
                    demanded = self.repository.retry_locked_write(partial(start_segment, index), checkpoint)
                    # Promote only synthesis priority. Asset and cast identity
                    # stay tied to the original request and committed plan.
                    provider_context = dict(scene_context, source_type="current_story") if demanded else scene_context
                    phase = "synthesis"
                    # Only plain values cross network boundaries; no ORM lazy
                    # load or open transaction is needed while MiniMax responds.
                    with diagnostic_context(segment_index=index):
                        emit_diagnostic("voice_stage", phase="synthesis", outcome="started")
                        if cast_scenes and cast_provider is not None:
                            speech = render_scene(
                                cast_provider, provider_context, cast_scenes[index], voice_id, speed, progress, designer
                            )
                        else:
                            speech = synthesize_scene(
                                provider_context, voice_id, scene_speed, on_progress=progress
                            )
                    if (
                        speech.playback_mode != "audio"
                        or speech.storage_path is None
                        or speech.duration_ms is None
                    ):
                        raise RuntimeError(f"provider returned no audio for scene {index}")
                    asset_context = dict(scene_context)
                    asset_context["paragraph_cues"] = [
                        {"paragraph_index": 0, "start_ms": 0, "end_ms": int(speech.duration_ms)}
                    ]
                    if speech.paragraph_cues and speech.paragraph_cues[0].word_cues:
                        asset_context["paragraph_cues"][0]["word_cues"] = speech.paragraph_cues[0].word_cues
                    phase = "persistence"
                    asset_id = persist_audio(speech, asset_context, scene_speed, index)
                    if index == 0:
                        signal_first_audio(user_id, job_id)
                    emit_diagnostic("voice_stage", phase="synthesis", outcome="success", segment_index=index, asset_id=asset_id, persisted=True)
                    active_index = None
                    phase = "synthesis"
            else:
                job = self.repository.get_job(job_id, user_id)
                if job is None:
                    raise RuntimeError("voice reading job disappeared during processing")
                for segment in job.segments:
                    if segment.status != "ready":
                        segment.status = "processing"
                commit()

            job = self.repository.get_job(job_id, user_id)
            if job is None:
                raise RuntimeError("voice reading job disappeared during processing")
            paths = [
                str(segment.asset.storage_path)
                for segment in job.segments
                if segment.status == "ready" and segment.asset is not None
            ]
            self.repository.db.rollback()
            checkpoint()
            assemble_scenes = getattr(self.provider, "assemble_scenes", None)
            if callable(assemble_scenes) and len(paths) == len(paragraphs):
                phase = "assembly"
                emit_diagnostic("voice_stage", phase=phase, outcome="started", count=len(paths))
                speech = assemble_scenes(
                    paths, {**chapter_context, "text_hash": assembly_hash}, voice_id, speed, on_progress=progress
                )
            else:
                speech = self.provider.synthesize(
                    {**chapter_context, "text_hash": text_hash}, voice_id, speed, on_progress=progress
                )
            if (
                speech.playback_mode != "audio"
                or speech.storage_path is None
                or speech.duration_ms is None
            ):
                raise RuntimeError("provider returned no high-quality chapter audio")
            if len(speech.paragraph_cues) != len(paragraphs):
                raise RuntimeError("provider returned incomplete paragraph cues")
            asset_context = dict(chapter_context, text_hash=text_hash)
            asset_context["paragraph_cues"] = [
                {
                    "paragraph_index": cue.paragraph_index,
                    "start_ms": cue.start_ms,
                    "end_ms": cue.end_ms,
                    **({"word_cues": cue.word_cues} if cue.word_cues else {}),
                }
                for cue in speech.paragraph_cues
            ]
            phase = "persistence"
            asset_id = persist_audio(speech, asset_context, speed)
            emit_diagnostic("voice_job", phase="delivery", outcome="success", asset_id=asset_id, persisted=True)
        except TTSSynthesisCancelled:
            emit_diagnostic("voice_job", phase="shutdown", outcome="cancelled", segment_index=active_index, retryable=True)
            # Cancellation is recoverable, not a generation failure. Roll back
            # uncommitted assets and use the same lease fence as normal writes.
            self.repository.db.rollback()
            job = self.repository.get_job(job_id, user_id)
            if job is not None:
                for segment in job.segments:
                    if segment.status != "ready":
                        segment.status = "queued"
                        segment.error_code = segment.error_message = None
            self.repository.commit_processing_changes(
                user_id, job_id, lease_token, terminal_status="queued"
            )
            return self.get_job(user_id, job_id)
        except Exception as error:
            emit_diagnostic("voice_job", phase=phase, outcome="failure", error=error,
                            segment_index=active_index, persisted=False)
            error_code = {"narration_plan": "narration_plan_failed", "assembly": "tts_assembly_failed",
                          "persistence": "tts_persistence_failed"}.get(phase, "tts_generation_failed")
            # Flush/commit failures invalidate the Session. Roll back before any
            # recovery query, and keep already committed segments untouched.
            self.repository.db.rollback()
            try:
                return self._mark_processing_job_failed(
                    user_id=user_id, job_id=job_id, lease_token=lease_token,
                    error_code=error_code, error=error,
                    public_message="High-quality narration could not be generated",
                    active_index=active_index,
                )
            except Exception as persistence_error:
                self.repository.db.rollback()
                emit_diagnostic("voice_job", phase="failure_persistence", outcome="failure",
                                error=persistence_error, error_code=error_code, persisted=False)
                raise
        return self.get_job(user_id, job_id)

    @staticmethod
    def _ensure_narration_plan(context: Dict[str, Any], paragraphs: list[str]) -> Dict[str, Any]:
        plan, _ = StoryVoiceReadingService._ensure_narration_plan_with_metrics(context, paragraphs)
        return plan

    @staticmethod
    def _ensure_narration_plan_with_metrics(
        context: Dict[str, Any], paragraphs: list[str]
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        fallback_plan = build_legacy_narration_plan(paragraphs)
        raw_plan = context.get("narration_plan")
        if raw_plan is not None:
            try:
                plan = parse_narration_plan(raw_plan, paragraph_count=len(paragraphs))
            except NarrationPlanValidationError as error:
                logger.warning(
                    "Stored narration plan is invalid; using deterministic fallback: %s",
                    error,
                )
                return fallback_plan, StoryVoiceReadingService._narration_metrics(
                    source="deterministic-fallback",
                    fallback_reason="stored_plan_invalid",
                )
            normalized_plan = {
                "segments": [segment.__dict__ for segment in plan.segments],
                "source": (
                    str(raw_plan.get("source") or "story-model")
                    if isinstance(raw_plan, dict)
                    else "story-model"
                ),
            }
            stored_metrics = context.get("narration_plan_metrics")
            if isinstance(stored_metrics, dict):
                return normalized_plan, StoryVoiceReadingService._sanitize_narration_metrics(
                    stored_metrics
                )
            return normalized_plan, StoryVoiceReadingService._narration_metrics(source="stored")

        # AI is the preferred enhancement path. The deterministic plan was
        # prepared above so every AI failure has a valid local fallback.
        if not get_feature("ai_narration_plan"):
            return fallback_plan, StoryVoiceReadingService._narration_metrics(
                source="deterministic-fallback", fallback_reason="feature_disabled"
            )
        if os.getenv("STORY_TTS_DISABLE_NARRATION_PLAN_AI") == "1":
            return fallback_plan, StoryVoiceReadingService._narration_metrics(
                source="deterministic-fallback", fallback_reason="kill_switch"
            )
        generator: Optional[NarrationPlanGenerator] = None
        try:
            from src.ai.client import AIClient

            client = AIClient()
            if not getattr(client, "api_key", None):
                return fallback_plan, StoryVoiceReadingService._narration_metrics(
                    source="deterministic-fallback", fallback_reason="missing_api_key"
                )
            generator = NarrationPlanGenerator(client)
            generated = generator.generate("\n\n".join(paragraphs))
            parse_narration_plan(generated, paragraph_count=len(paragraphs))
            return generated, StoryVoiceReadingService._sanitize_narration_metrics(
                getattr(generator, "last_metrics", {}), source="ai"
            )
        except Exception as error:
            generator_metrics = getattr(generator, "last_metrics", {})
            reason = StoryVoiceReadingService._narration_failure_reason(error, generator_metrics)
            metrics = StoryVoiceReadingService._sanitize_narration_metrics(
                generator_metrics,
                source="deterministic-fallback",
                fallback_reason=reason,
            )
            logger.warning(
                "AI narration plan failed; using deterministic fallback reason=%s error_type=%s",
                reason,
                type(error).__name__,
            )
            return fallback_plan, metrics

    @staticmethod
    def _narration_metrics(
        *,
        source: str,
        fallback_reason: Optional[str] = None,
        ai_attempts: int = 0,
        output_token_budgets: Optional[list[int]] = None,
        duration_ms: int = 0,
    ) -> Dict[str, Any]:
        return {
            "source": source,
            "fallback_reason": fallback_reason,
            "ai_attempts": max(0, int(ai_attempts)),
            "output_token_budgets": list(output_token_budgets or []),
            "duration_ms": max(0, int(duration_ms)),
        }

    @staticmethod
    def _sanitize_narration_metrics(
        raw: Any,
        *,
        source: Optional[str] = None,
        fallback_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        value = raw if isinstance(raw, dict) else {}
        raw_budgets = value.get("output_token_budgets")
        budgets = (
            [int(item) for item in raw_budgets if isinstance(item, int) and item >= 0]
            if isinstance(raw_budgets, list)
            else []
        )
        raw_source = value.get("source")
        raw_reason = value.get("fallback_reason")
        raw_attempts = value.get("ai_attempts")
        raw_duration = value.get("duration_ms")
        return StoryVoiceReadingService._narration_metrics(
            source=source or (str(raw_source) if raw_source else "stored"),
            fallback_reason=(
                fallback_reason
                if fallback_reason is not None
                else str(raw_reason) if raw_reason else None
            ),
            ai_attempts=(int(raw_attempts) if isinstance(raw_attempts, int) else 0),
            output_token_budgets=budgets,
            duration_ms=(int(raw_duration) if isinstance(raw_duration, int) else 0),
        )

    @staticmethod
    def _narration_failure_reason(error: Exception, metrics: Any) -> str:
        if isinstance(metrics, dict) and metrics.get("fallback_reason"):
            return str(metrics["fallback_reason"])
        from src.ai.client import AIResponseTruncatedError

        if isinstance(error, AIResponseTruncatedError):
            return "truncated"
        if isinstance(error, NarrationPlanValidationError):
            return "json_parse_error" if "valid JSON" in str(error) else "validation_error"
        if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower():
            return "timeout"
        return "api_error"

    @staticmethod
    def _log_narration_plan_decision(job_id: int, metrics: Dict[str, Any]) -> None:
        emit_diagnostic("voice_narration_plan", phase="narration_plan", outcome="success",
                        job_id=job_id, reason=metrics.get("fallback_reason"),
                        used_fallback=metrics.get("source") == "deterministic-fallback",
                        attempt=metrics.get("ai_attempts"), duration_ms=metrics.get("duration_ms"))

    def _mark_processing_job_failed(
        self,
        *,
        user_id: int,
        job_id: int,
        lease_token: Any,
        error_code: str,
        error: Exception,
        public_message: str,
        active_index: Optional[int] = None,
    ) -> VoiceReadingJobResponse:
        failed_job = self.repository.get_job(job_id, user_id)
        if failed_job is not None:
            for segment in failed_job.segments:
                if segment.status == "ready":
                    continue
                if active_index is not None and int(segment.paragraph_index) != active_index:
                    continue
                segment.status = "failed"
                segment.error_code = error_code
                segment.error_message = str(error)
        if (
            self.repository.commit_processing_changes(
                user_id,
                job_id,
                lease_token,
                terminal_status="failed",
                error_code=error_code,
                error_message=public_message,
            )
            is None
        ):
            return self.get_job(user_id, job_id)
        return self.get_job(user_id, job_id)

    def _find_reusable_asset_with_cues(
        self,
        *,
        user_id: int,
        text_hash: str,
        voice_id: str,
        speed: float,
        provider: str,
        model: str,
        paragraph_count: int,
    ) -> tuple[Optional[Any], Optional[tuple[ParagraphCue, ...]]]:
        asset = self.repository.find_ready_asset(
            text_hash=text_hash,
            voice_id=voice_id,
            speed=speed,
            provider=provider,
            model=model,
            user_id=user_id,
        )
        if asset is None:
            return None, None
        # A pre-upgrade chapter may share the single-scene text checksum.
        # Keep it usable by its original job, even after a paragraph merge.
        context: Dict[str, Any] = asset.context_json if isinstance(asset.context_json, dict) else {}
        original = context.get("text")
        if isinstance(original, str):
            paragraphs = split_story_paragraphs(original)
            if len(paragraphs) != paragraph_count:
                return None, None
            if not context.get("cast_plan"):
                layout = paragraph_hash(paragraphs)
                prior_key = _solo_audio_key(
                    self.provider, layout, speed, context.get("narration_plan")
                )
                if prior_key != layout and audio_key(prior_key, context.get("speech_controls")) != text_hash:
                    return None, None
        if not self._is_valid_cached_asset(asset):
            self.repository.invalidate_asset(
                asset,
                "Generated MiniMax chapter audio is missing or invalid",
            )
            return None, None
        cues = self._paragraph_cues_from_asset(asset, paragraph_count)
        if cues is None:
            self.repository.invalidate_asset(
                asset,
                "Generated MiniMax chapter audio is missing paragraph cues",
            )
            return None, None
        return asset, cues

    @staticmethod
    def _paragraph_cues_from_asset(
        asset: Any,
        paragraph_count: int,
    ) -> Optional[tuple[ParagraphCue, ...]]:
        context = asset.context_json if isinstance(asset.context_json, dict) else {}
        raw_cues = context.get("paragraph_cues")
        if not isinstance(raw_cues, list) or len(raw_cues) != paragraph_count:
            return None
        cues: list[ParagraphCue] = []
        previous_end = 0
        try:
            for expected_index, raw_cue in enumerate(raw_cues):
                if not isinstance(raw_cue, dict):
                    return None
                cue = ParagraphCue(
                    paragraph_index=int(raw_cue["paragraph_index"]),
                    start_ms=int(raw_cue["start_ms"]),
                    end_ms=int(raw_cue["end_ms"]),
                )
                if (
                    cue.paragraph_index != expected_index
                    or cue.start_ms < previous_end
                    or cue.end_ms <= cue.start_ms
                    or cue.end_ms > int(asset.duration_ms)
                ):
                    return None
                cues.append(cue)
                previous_end = cue.end_ms
        except (KeyError, TypeError, ValueError):
            return None
        return tuple(cues)

    @staticmethod
    def _attach_ready_asset(job: Any, asset: Any, cues: tuple[ParagraphCue, ...]) -> None:
        cues_by_index = {cue.paragraph_index: cue for cue in cues}
        for segment in job.segments:
            cue = cues_by_index.get(int(segment.paragraph_index))
            if cue is None or cue.start_ms < 0 or cue.end_ms <= cue.start_ms:
                raise RuntimeError("provider returned invalid paragraph cues")
            segment.asset = asset
            segment.start_ms = cue.start_ms
            segment.end_ms = cue.end_ms
            segment.status = "ready"
            segment.error_code = None
            segment.error_message = None

    def _is_valid_cached_asset(self, asset: Any) -> bool:
        validator = getattr(self.provider, "is_valid_cached_asset", None)
        if not callable(validator):
            return True
        return bool(validator(str(asset.storage_path)))

    def get_job(self, user_id: int, job_id: int) -> VoiceReadingJobResponse:
        job = self.repository.get_job(job_id, user_id)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        metadata = self.provider.metadata()
        response = self._reading_response(job, metadata.provider, metadata.model)
        return VoiceReadingJobResponse(**response.model_dump())

    def _reading_response(self, job: Any, provider: str, model: str) -> StoryVoiceReadingResponse:
        segments = [self._segment_response(segment) for segment in job.segments]
        first_ready = next((segment for segment in segments if segment.audio_url), None)
        if first_ready is None and job.asset is not None:
            first_ready = VoiceReadingSegmentResponse(
                paragraph_index=0,
                status="ready",
                audio_url=str(job.asset.storage_path),
                asset_id=int(job.asset.asset_id),
                duration_ms=int(job.asset.duration_ms),
                media_type=media_type_for_voice_asset(str(job.asset.storage_path)),
            )
            if not segments:
                segments = [first_ready]
        playback_mode = "audio" if first_ready is not None else "unavailable"
        error_code = str(job.error_code) if job.error_code is not None else None
        message = str(job.error_message) if job.error_message is not None else ""
        has_metrics = isinstance(job.context_json, dict) and isinstance(
            job.context_json.get("narration_plan_metrics"), dict
        )
        metrics = self._sanitize_narration_metrics(
            job.context_json.get("narration_plan_metrics") if has_metrics else None
        )
        return StoryVoiceReadingResponse(
            job_id=int(job.job_id),
            status=str(job.status),
            audio_url=first_ready.audio_url if first_ready is not None else None,
            asset_id=first_ready.asset_id if first_ready is not None else None,
            duration_ms=(
                int(job.asset.duration_ms)
                if job.asset is not None
                else first_ready.duration_ms if first_ready is not None else None
            ),
            playback_mode=playback_mode,
            provider=provider,
            model=model,
            media_type=first_ready.media_type if first_ready is not None else None,
            error_code=error_code,
            message=message,
            narration_plan_source=metrics["source"] if has_metrics else None,
            narration_plan_fallback_reason=(metrics["fallback_reason"] if has_metrics else None),
            narration_plan_ai_attempts=metrics["ai_attempts"] if has_metrics else None,
            narration_plan_duration_ms=metrics["duration_ms"] if has_metrics else None,
            narration_plan_output_token_budgets=(
                metrics["output_token_budgets"] if has_metrics else []
            ),
            segments=segments,
        )

    @staticmethod
    def _segment_response(segment: Any) -> VoiceReadingSegmentResponse:
        asset = segment.asset
        storage_path = str(asset.storage_path) if asset is not None else None
        duration = (
            int(segment.end_ms) - int(segment.start_ms)
            if segment.start_ms is not None and segment.end_ms is not None
            else int(asset.duration_ms) if asset is not None else None
        )
        # A scene has just one cue at index zero, even for later paragraphs.
        # Once assembled the same asset contains the entire chapter's cues.
        context = getattr(asset, "context_json", None)
        cues = context.get("paragraph_cues") if isinstance(context, dict) else None
        words: WordCues = ()
        if isinstance(cues, list) and duration:
            index = 0 if len(cues) == 1 else int(segment.paragraph_index)
            if 0 <= index < len(cues) and isinstance(cues[index], dict):
                words = validated_word_cues(cues[index].get("word_cues"), duration)
        return VoiceReadingSegmentResponse(
            paragraph_index=int(segment.paragraph_index),
            status=str(segment.status),
            audio_url=storage_path,
            asset_id=int(asset.asset_id) if asset is not None else None,
            duration_ms=duration,
            word_cues=list(words),
            start_ms=int(segment.start_ms) if segment.start_ms is not None else None,
            end_ms=int(segment.end_ms) if segment.end_ms is not None else None,
            media_type=(media_type_for_voice_asset(storage_path) if storage_path else None),
            error_code=str(segment.error_code) if segment.error_code else None,
        )


def media_type_for_voice_asset(storage_path: str) -> str:
    suffix = storage_path.rsplit("?", 1)[0].rsplit(".", 1)[-1].lower()
    if suffix in {"mp3", "mpeg"}:
        return "audio/mpeg"
    if suffix == "m4a":
        return "audio/mp4"
    if suffix == "ogg":
        return "audio/ogg"
    return "audio/wav"


def story_auto_read_default_enabled() -> bool:
    return build_minimax_config().story_auto_read_default_enabled


def normalize_text_hash(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def legacy_timing_matches(job: VoiceReadingJob, layout: str) -> bool:
    """An older client can also save progress on a newly rendered recording."""
    context = job.context_json
    if context.get("cast_plan"):
        return True
    plan = context.get("narration_plan")
    if plan is not None and not (isinstance(plan, dict) and plan.get("source") == "deterministic-fallback"):
        return False
    speed = float(job.speed)
    if speed == 1.0:
        return True
    # Old solo jobs stored the chosen speed but rendered the plan speed alone.
    # Only an asset with the actual speed in its rendering key proves otherwise.
    return bool(
        job.asset is not None and job.asset.status == "ready"
        and job.asset.text_hash == _solo_render_key(layout, speed, None)
    )


def _solo_render_key(layout: str, speed: float, plan: Optional[Dict[str, Any]]) -> str:
    return story_cast.fingerprint(["solo-v2", layout, speed, plan])


def _solo_audio_key(
    provider: StoryTTSProvider, layout: str, speed: float, plan: Optional[Dict[str, Any]]
) -> str:
    """Keep unaffected 1x audio, but avoid old clips that ignored user tempo or a custom plan."""
    if not callable(getattr(provider, "synthesize_scene", None)):
        return layout
    if isinstance(plan, dict) and plan.get("source") == "deterministic-fallback":
        plan = None
    if speed == 1.0 and plan is None:
        return layout
    return _solo_render_key(layout, speed, plan)


def paragraph_hash(paragraphs: list[str]) -> str:
    """Match the browser's ordered list of whitespace-normalized spoken paragraphs."""
    return "p1-" + story_cast.fingerprint([" ".join(paragraph.split()) for paragraph in paragraphs])


def split_story_paragraphs(text: str) -> list[str]:
    """Return stable, non-empty story paragraphs while preserving internal line breaks."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    return [
        paragraph.strip() for paragraph in re.split(r"\n\s*\n+", normalized) if paragraph.strip()
    ]
