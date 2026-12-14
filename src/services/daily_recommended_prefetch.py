"""Speculative next-day generation for one recommended daily branch."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional, cast

from src.ai.models import GameEvent
from src.database.query_types import as_sql_condition
from src.game.round.daily_choice_processor import project_daily_choice
from src.services.daily_recommended_prefetch_repository import (
    DailyRecommendedPrefetchRepository,
)
from src.observability.request_context import bind_current_context
from src.observability.diagnostics import diagnostic_context, emit_diagnostic

logger = logging.getLogger(__name__)
_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


@dataclass(frozen=True)
class ChoicePrefetchResolution:
    task_id: Optional[int]
    fingerprint: str
    recommended_selected: bool
    next_event: Optional[GameEvent]


@dataclass(frozen=True)
class DemandedPrefetchProbe:
    task_id: Optional[int]
    status: str
    pending: bool
    event: Optional[GameEvent]


def canonical_prefetch_fingerprint(state: Any, event: GameEvent) -> str:
    """Hash source state and event for provenance and drift diagnostics."""

    if hasattr(state, "model_dump"):
        state_data = state.model_dump(mode="json")
    elif isinstance(state, dict):
        state_data = dict(state)
    else:
        raise TypeError("unsupported_player_state")
    state_data.pop("resume_view", None)
    payload = {
        "state": state_data,
        "event": event.model_dump(mode="json"),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def generate_speculative_next_event(
    state: Any,
    event: GameEvent,
    *,
    option_index: int,
    language: str,
    generate_event: Callable[[Any], GameEvent],
) -> GameEvent:
    """Generate from the canonical projected settlement without live mutation."""

    projection = project_daily_choice(
        state,
        event,
        option_index=option_index,
        language=language,
    )
    next_event = generate_event(projection.state)
    if not isinstance(next_event, GameEvent):
        raise RuntimeError("recommended_prefetch_returned_no_event")
    return next_event


def resolve_choice_prefetch(
    repository: DailyRecommendedPrefetchRepository,
    *,
    game_id: int,
    state: Any,
    event: GameEvent,
    option_index: int,
) -> ChoicePrefetchResolution:
    """Resolve a ready hit or mark the matching in-flight task as demanded.

    Task identity is the versioned daily branch. The full state fingerprint is
    retained only to report source drift caused by harmless background updates.
    """

    fingerprint = canonical_prefetch_fingerprint(state, event)
    timeline = (
        state.get("timeline")
        if isinstance(state, dict)
        else getattr(state, "timeline", None)
    )
    raw_day_index = timeline.get("day_index") if isinstance(timeline, dict) else 0
    day_index = int(raw_day_index or 0)
    recommended = [
        index for index, option in enumerate(event.options) if option.likely_choice
    ]
    recommended_selected = recommended == [option_index]
    if not recommended_selected:
        repository.invalidate_event(
            game_id=game_id,
            event_id=event.event_id,
            revision=event.revision,
            selected_option_index=option_index,
        )
        logger.info(
            "daily_recommended_prefetch_metric action=choice selected=false "
            "identity_hit=false state_drift=false status=invalidated "
            "fallback_reason=non_recommended_selection game_id=%s event_id=%s "
            "option_index=%s",
            game_id,
            event.event_id,
            option_index,
        )
        return ChoicePrefetchResolution(
            task_id=None,
            fingerprint=fingerprint,
            recommended_selected=False,
            next_event=None,
        )

    task = repository.mark_demanded(
        game_id=game_id,
        event_id=event.event_id,
        revision=event.revision,
        day_index=day_index,
        option_index=option_index,
        state_fingerprint=fingerprint,
    )
    next_event = None
    fallback_reason = "none"
    if task is not None and task.status in {"story_ready", "ready"}:
        payload = task.next_event_json
        if isinstance(payload, dict):
            try:
                next_event = GameEvent.model_validate(payload)
            except (TypeError, ValueError):
                fallback_reason = "invalid_payload"
        else:
            fallback_reason = "missing_payload"
    elif task is None:
        fallback_reason = "identity_miss"
    else:
        fallback_reason = "prefetch_pending"
    identity_hit = task is not None
    state_drift = bool(
        task is not None
        and getattr(task, "state_fingerprint", None) != fingerprint
    )
    logger.info(
        "daily_recommended_prefetch_metric action=choice selected=true "
        "hit=%s identity_hit=%s state_drift=%s status=%s "
        "fallback_reason=%s game_id=%s event_id=%s option_index=%s",
        str(next_event is not None).lower(),
        str(identity_hit).lower(),
        str(state_drift).lower(),
        getattr(task, "status", "absent"),
        fallback_reason,
        game_id,
        event.event_id,
        option_index,
    )
    return ChoicePrefetchResolution(
        task_id=int(task.prefetch_id) if task is not None else None,
        fingerprint=fingerprint,
        recommended_selected=True,
        next_event=next_event,
    )


def resolve_choice_prefetch_for_game(
    *, game_id: int, game_loop: Any, option_index: int
) -> ChoicePrefetchResolution:
    """Resolve and durably record one live choice against its speculative job."""

    from src.database.models import SessionLocal

    event = game_loop.current_event
    state = game_loop.player_state
    if event is None or state is None:
        return ChoicePrefetchResolution(None, "", False, None)
    db = SessionLocal()
    try:
        resolution = resolve_choice_prefetch(
            DailyRecommendedPrefetchRepository(db),
            game_id=game_id,
            state=state,
            event=event,
            option_index=option_index,
        )
        db.commit()
        return resolution
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def finalize_choice_prefetch(resolution: ChoicePrefetchResolution) -> None:
    """Consume a ready hit only after canonical choice persistence succeeds."""

    if resolution.task_id is None or resolution.next_event is None:
        return
    from src.database.models import SessionLocal

    db = SessionLocal()
    try:
        DailyRecommendedPrefetchRepository(db).consume_task(resolution.task_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def invalidate_daily_recommended_prefetch_for_event(
    *, game_id: int, event_id: str, revision: int
) -> int:
    """Fence speculative output for one persisted event version."""

    from config.feature_flags import get_feature
    from src.database.models import SessionLocal

    if not get_feature("daily_recommended_prefetch"):
        return 0
    if not event_id or revision < 1:
        return 0
    db = SessionLocal()
    try:
        count = DailyRecommendedPrefetchRepository(db).invalidate_event(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
        )
        db.commit()
        return count
    except Exception:
        db.rollback()
        logger.exception("Failed to invalidate daily recommended prefetch")
        return 0
    finally:
        db.close()


def invalidate_daily_recommended_prefetch_for_current_event(
    *, game_id: int, game_loop: Any
) -> int:
    """Fence speculative output before a rewrite, regeneration, or custom choice."""

    event = getattr(game_loop, "current_event", None)
    if event is None:
        return 0
    return invalidate_daily_recommended_prefetch_for_event(
        game_id=game_id,
        event_id=str(event.event_id),
        revision=int(event.revision),
    )


def refresh_daily_recommended_prefetch_for_current_event(
    *,
    game_id: int,
    user_id: Optional[int],
    game_loop: Any,
    submitter: Optional[Callable[[Callable[[], None]], Any]] = None,
) -> Optional[int]:
    """Rebuild the speculative branch after a semantic generation-setting edit."""

    invalidate_daily_recommended_prefetch_for_current_event(
        game_id=game_id,
        game_loop=game_loop,
    )
    return ensure_daily_recommended_prefetch(
        game_id=game_id,
        user_id=user_id,
        game_loop=game_loop,
        submitter=submitter,
    )


def _get_prefetch_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="daily-recommended-prefetch"
            )
        return _executor


def shutdown_daily_recommended_prefetch(wait: bool = True) -> None:
    global _executor
    with _executor_lock:
        executor = _executor
        _executor = None
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=not wait)


def cleanup_expired_daily_recommended_prefetch(
    *, now: Optional[datetime] = None, retention_days: int = 7
) -> int:
    """Remove expired speculative rows and unconsumed narration assets."""

    from sqlalchemy import or_
    from sqlalchemy.sql.elements import ColumnElement

    from src.database.models import (
        DailyRecommendedPrefetch,
        GeneratedVoiceAsset,
        SessionLocal,
        VoiceReadingJob,
        VoiceReadingSegment,
    )
    from src.services.story_tts_provider import generated_voice_file_path

    cutoff = (now or datetime.utcnow()) - timedelta(days=retention_days)
    db = SessionLocal()
    files_to_remove: set[Path] = set()
    removed = 0
    try:
        expired = (
            db.query(DailyRecommendedPrefetch)
            .filter(
                as_sql_condition(DailyRecommendedPrefetch.updated_at < cutoff),
                or_(
                    DailyRecommendedPrefetch.status.in_(
                        {"failed", "invalidated", "consumed"}
                    ),
                    cast(
                        ColumnElement[bool],
                        (
                            DailyRecommendedPrefetch.status.in_(
                                {"queued", "processing", "story_ready", "ready"}
                            )
                            & DailyRecommendedPrefetch.demanded.is_(False)
                        ),
                    ),
                ),
            )
            .all()
        )
        for task in expired:
            # Consumed narration is now formal story media and must survive the
            # speculative task's retention window.
            raw_job_id = getattr(task, "tts_job_id", None)
            job = db.get(VoiceReadingJob, int(raw_job_id)) if raw_job_id else None
            if job is not None and task.status != "consumed":
                other_task_count = (
                    db.query(DailyRecommendedPrefetch)
                    .filter(
                        DailyRecommendedPrefetch.tts_job_id == job.job_id,
                        DailyRecommendedPrefetch.prefetch_id != task.prefetch_id,
                    )
                    .count()
                )
                if other_task_count == 0:
                    asset_ids = {
                        int(asset_id)
                        for asset_id in [job.asset_id]
                        + [segment.asset_id for segment in job.segments]
                        if asset_id is not None
                    }
                    setattr(task, "tts_job_id", None)
                    db.flush()
                    db.delete(job)
                    db.flush()
                    for asset_id in asset_ids:
                        referenced = (
                            db.query(VoiceReadingJob)
                            .filter(VoiceReadingJob.asset_id == asset_id)
                            .count()
                            + db.query(VoiceReadingSegment)
                            .filter(VoiceReadingSegment.asset_id == asset_id)
                            .count()
                        )
                        asset = db.get(GeneratedVoiceAsset, asset_id)
                        if (
                            referenced == 0
                            and asset is not None
                            and asset.source_type == "recommended_prefetch"
                        ):
                            file_name = Path(
                                urlparse(str(asset.storage_path)).path
                            ).name
                            file_path = generated_voice_file_path(file_name)
                            if file_path is not None:
                                files_to_remove.add(file_path)
                                files_to_remove.add(file_path.with_suffix(".srt"))
                            db.delete(asset)
            db.delete(task)
            removed += 1
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to clean expired daily recommended prefetches")
        return 0
    finally:
        db.close()

    for file_path in files_to_remove:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove expired narration asset %s", file_path)
    if removed:
        logger.info(
            "daily_recommended_prefetch_metric action=cleanup removed=%s",
            removed,
        )
    return removed


def ensure_daily_recommended_prefetch(
    *,
    game_id: int,
    user_id: Optional[int],
    game_loop: Any,
    submitter: Optional[Callable[[Callable[[], None]], Any]] = None,
) -> Optional[int]:
    """Idempotently enqueue the current daily event's recommended branch."""

    from config.feature_flags import get_feature
    from src.database.models import SessionLocal
    from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline

    if not get_feature("daily_recommended_prefetch"):
        return None
    cleanup_expired_daily_recommended_prefetch()
    state = getattr(game_loop, "player_state", None)
    event = getattr(game_loop, "current_event", None)
    if state is None or event is None or not is_daily_timeline(state):
        return None
    recommended = [
        index for index, option in enumerate(event.options) if option.likely_choice
    ]
    if len(recommended) != 1:
        logger.warning(
            "Skipping daily recommended prefetch without exactly one "
            "recommendation: game=%s event=%s",
            game_id,
            event.event_id,
        )
        return None
    timeline = normalize_daily_timeline(state.timeline)
    fingerprint = canonical_prefetch_fingerprint(state, event)
    snapshot_state = state.model_copy(deep=True)
    snapshot_event = event.model_copy(deep=True)

    db = SessionLocal()
    try:
        voice_id = None
        voice_speed = None
        if user_id is not None and get_feature("daily_recommended_tts_prefetch"):
            from src.services.story_voice_reading import (
                story_auto_read_default_enabled,
            )
            from src.services.story_voice_repository import (
                StoryVoiceReadingRepository,
            )

            settings = StoryVoiceReadingRepository(db).get_settings(user_id)
            auto_read_enabled = (
                bool(settings.auto_read_enabled)
                if settings is not None
                else story_auto_read_default_enabled()
            )
            if auto_read_enabled:
                voice_id = (
                    str(settings.selected_voice_color)
                    if settings is not None and settings.selected_voice_color
                    else "warm_female"
                )
                voice_speed = (
                    float(settings.selected_speed)
                    if settings is not None and settings.selected_speed is not None
                    else 1.0
                )
        task = DailyRecommendedPrefetchRepository(db).enqueue(
            game_id=game_id,
            user_id=user_id,
            event_id=event.event_id,
            revision=event.revision,
            day_index=int(timeline["day_index"]),
            option_index=recommended[0],
            state_fingerprint=fingerprint,
            voice_id=voice_id,
            voice_speed=voice_speed,
        )
        task_id = int(task.prefetch_id)
        saved_voice_id = str(task.voice_id) if task.voice_id is not None else None
        saved_voice_speed = (
            float(task.voice_speed) if task.voice_speed is not None else None
        )
        saved_status = str(task.status)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to enqueue daily recommended prefetch")
        return None
    finally:
        db.close()

    logger.info(
        "daily_recommended_prefetch_metric action=shown task_id=%s "
        "game_id=%s event_id=%s option_index=%s status=%s tts_requested=%s",
        task_id,
        game_id,
        event.event_id,
        recommended[0],
        saved_status,
        saved_voice_id is not None,
    )

    def callback() -> None:
        _run_prefetch_worker(
            task_id=task_id,
            source_loop=game_loop,
            snapshot_state=snapshot_state,
            snapshot_event=snapshot_event,
            option_index=recommended[0],
            language=str(getattr(game_loop, "language", "zh") or "zh"),
            user_id=user_id,
            game_id=game_id,
            voice_id=saved_voice_id,
            voice_speed=saved_voice_speed,
        )

    if submitter is not None:
        submitter(callback)
    else:
        _get_prefetch_executor().submit(bind_current_context(callback))
    return task_id


def _generate_with_isolated_game_loop(
    source_loop: Any, projected_state: Any
) -> GameEvent:
    from src.game.game_loop import GameLoop

    speculative_loop = GameLoop(
        language=str(getattr(source_loop, "language", "zh") or "zh"),
        ai_generator=source_loop.ai_generator,
        quality_level=getattr(source_loop, "quality_level", None),
    )
    speculative_loop.player_state = projected_state
    speculative_loop.current_event = None
    event = speculative_loop.generate_round_event(
        session=None,
        operation_id="daily-recommended-prefetch",
    )
    if event is None:
        raise RuntimeError("recommended_prefetch_returned_no_event")
    return event


def _validate_prefetch_event_date(state: Any, event: GameEvent) -> None:
    """Reject generated events that are not for the projected next day."""

    from src.game.daily_timeline import normalize_daily_timeline

    expected_story_date = normalize_daily_timeline(state.timeline)["current_date"]
    if event.story_date != expected_story_date:
        raise RuntimeError(
            "recommended_prefetch_story_date_mismatch: "
            f"expected {expected_story_date}, got {event.story_date}"
        )


def _run_prefetch_task(worker: Callable[..., None], **kwargs: Any) -> None:
    task_id = kwargs["task_id"]
    with diagnostic_context(game_id=kwargs["game_id"], user_id=kwargs.get("user_id"),
                            job_id=task_id, job_type="daily_recommended_prefetch",
                            operation_id=f"daily-prefetch:{task_id}", attempt_id=uuid.uuid4().hex):
        emit_diagnostic("prefetch_operation", phase="claim", outcome="started")
        try:
            worker(**kwargs)
        except Exception as error:
            # Includes session creation/rollback/close failures: no silent Future exception.
            emit_diagnostic("prefetch_operation", phase="worker", outcome="failed", error=error)


def _persist_prefetch_failure(task_id: int, token: str, error: Exception, phase: str) -> None:
    from src.database.models import SessionLocal
    emit_diagnostic("prefetch_operation", phase=phase, outcome="failed", error=error)
    failed_db = None
    try:
        failed_db = SessionLocal()
        stored = DailyRecommendedPrefetchRepository(failed_db).mark_failed(task_id, token, error)
        failed_db.commit()
        emit_diagnostic("prefetch_failure_persistence", phase="save_failure",
                        outcome="passed" if stored else "stale", persisted=bool(stored))
    except Exception as persistence_error:
        emit_diagnostic("prefetch_failure_persistence", phase="save_failure", outcome="failed",
                        error=persistence_error, persisted=False)
        if failed_db is not None:
            failed_db.rollback()
    finally:
        if failed_db is not None:
            failed_db.close()


def _run_prefetch_worker(**kwargs: Any) -> None:
    _run_prefetch_task(_run_prefetch_worker_impl, **kwargs)


def _run_demanded_prefetch_worker(**kwargs: Any) -> None:
    _run_prefetch_task(_run_demanded_prefetch_worker_impl, **kwargs)


def _run_prefetch_worker_impl(
    *,
    task_id: int,
    source_loop: Any,
    snapshot_state: Any,
    snapshot_event: GameEvent,
    option_index: int,
    language: str,
    user_id: Optional[int],
    game_id: int,
    voice_id: Optional[str] = None,
    voice_speed: Optional[float] = None,
) -> None:
    from src.database.models import SessionLocal

    claim_db = SessionLocal()
    try:
        token = DailyRecommendedPrefetchRepository(claim_db).claim(task_id)
        claim_db.commit()
    except Exception as error:
        emit_diagnostic("prefetch_operation", phase="claim", outcome="failed", error=error)
        claim_db.rollback()
        logger.exception("Failed to claim daily recommended prefetch %s", task_id)
        return
    finally:
        claim_db.close()
    if token is None:
        return

    generation_started = time.monotonic()
    phase = "generation"
    emit_diagnostic("prefetch_operation", phase=phase, outcome="started", user_id=user_id)
    try:
        projection = project_daily_choice(
            snapshot_state,
            snapshot_event,
            option_index=option_index,
            language=language,
        )
        next_event = _generate_with_isolated_game_loop(source_loop, projection.state)
        phase = "validation"
        _validate_prefetch_event_date(projection.state, next_event)
        emit_diagnostic("prefetch_operation", phase=phase, outcome="passed", user_id=user_id)
        phase = "save"
        ready_db = SessionLocal()
        try:
            stored = DailyRecommendedPrefetchRepository(ready_db).mark_story_ready(
                task_id, token, next_event.model_dump(mode="json")
            )
            ready_db.commit()
        except Exception:
            ready_db.rollback()
            raise
        finally:
            ready_db.close()
        if not stored:
            emit_diagnostic("prefetch_operation", phase="save", outcome="stale", persisted=False, user_id=user_id)
            return
        emit_diagnostic("prefetch_operation", phase="save", outcome="completed", persisted=True, user_id=user_id)
        logger.info(
            "daily_recommended_prefetch_metric action=story_ready task_id=%s "
            "game_id=%s duration_ms=%s model_calls=1",
            task_id,
            game_id,
            int((time.monotonic() - generation_started) * 1000),
        )

        _prefetch_story_image(
            task_id=task_id, game_id=game_id, projected_state=projection.state, event=next_event,
        )
        phase = "promotion"
        _promote_demanded_prefetch(
            task_id=task_id,
            game_id=game_id,
            game_loop=source_loop,
        )
        if user_id is not None and voice_id is not None and voice_speed is not None:
            phase = "voice_enqueue"
            _prefetch_story_voice(
                task_id=task_id,
                user_id=user_id,
                game_id=game_id,
                projected_state=projection.state,
                event=next_event,
                voice_id=voice_id,
                speed=voice_speed,
            )
    except Exception as error:
        if phase in {"promotion", "voice_enqueue"}:
            emit_diagnostic("prefetch_postprocess", phase=phase, outcome="failed", error=error, persisted=True)
        else:
            _persist_prefetch_failure(task_id, token, error, phase)


def _run_demanded_prefetch_worker_impl(
    *,
    task_id: int,
    source_loop: Any,
    projected_state: Any,
    game_id: int,
) -> None:
    """Recover a queued or expired demanded job from committed next-day state."""

    from src.database.models import DailyRecommendedPrefetch, SessionLocal

    claim_db = SessionLocal()
    try:
        repository = DailyRecommendedPrefetchRepository(claim_db)
        token = repository.claim(task_id)
        task = claim_db.get(DailyRecommendedPrefetch, task_id)
        user_id = (
            int(task.user_id) if task is not None and task.user_id is not None else None
        )
        voice_id = str(task.voice_id) if task is not None and task.voice_id else None
        voice_speed = (
            float(task.voice_speed)
            if task is not None and task.voice_speed is not None
            else None
        )
        claim_db.commit()
    except Exception as error:
        emit_diagnostic("prefetch_operation", phase="claim", outcome="failed", error=error)
        claim_db.rollback()
        logger.exception("Failed to recover demanded recommended prefetch %s", task_id)
        return
    finally:
        claim_db.close()
    if token is None:
        return

    with diagnostic_context(user_id=user_id):
        generation_started = time.monotonic()
        phase = "generation"
        emit_diagnostic("prefetch_operation", phase=phase, outcome="started", user_id=user_id)
        try:
            next_event = _generate_with_isolated_game_loop(source_loop, projected_state)
            phase = "validation"
            _validate_prefetch_event_date(projected_state, next_event)
            emit_diagnostic("prefetch_operation", phase=phase, outcome="passed", user_id=user_id)
            phase = "save"
            ready_db = SessionLocal()
            try:
                stored = DailyRecommendedPrefetchRepository(ready_db).mark_story_ready(
                    task_id, token, next_event.model_dump(mode="json")
                )
                ready_db.commit()
            except Exception:
                ready_db.rollback()
                raise
            finally:
                ready_db.close()
            if not stored:
                emit_diagnostic("prefetch_operation", phase="save", outcome="stale", persisted=False, user_id=user_id)
                return
            emit_diagnostic("prefetch_operation", phase="save", outcome="completed", persisted=True, user_id=user_id)
            logger.info(
                "daily_recommended_prefetch_metric action=story_ready task_id=%s "
                "game_id=%s duration_ms=%s model_calls=1 recovered=true",
                task_id,
                game_id,
                int((time.monotonic() - generation_started) * 1000),
            )
            _prefetch_story_image(
                task_id=task_id, game_id=game_id, projected_state=projected_state, event=next_event,
            )
            phase = "promotion"
            _promote_demanded_prefetch(
                task_id=task_id,
                game_id=game_id,
                game_loop=source_loop,
            )
            if user_id is not None and voice_id is not None and voice_speed is not None:
                phase = "voice_enqueue"
                _prefetch_story_voice(
                    task_id=task_id,
                    user_id=user_id,
                    game_id=game_id,
                    projected_state=projected_state,
                    event=next_event,
                    voice_id=voice_id,
                    speed=voice_speed,
                )
        except Exception as error:
            if phase in {"promotion", "voice_enqueue"}:
                emit_diagnostic("prefetch_postprocess", phase=phase, outcome="failed", error=error, persisted=True)
            else:
                _persist_prefetch_failure(task_id, token, error, phase)


def probe_demanded_prefetch(
    *,
    game_id: int,
    game_loop: Any,
    submitter: Optional[Callable[[Callable[[], None]], Any]] = None,
) -> DemandedPrefetchProbe:
    """Join the speculative job selected by the latest committed daily choice."""

    from src.database.models import SessionLocal
    from src.game.daily_timeline import normalize_daily_timeline

    state = getattr(game_loop, "player_state", None)
    history = getattr(state, "day_history", None) or []
    latest = history[-1] if history else None
    if not isinstance(latest, dict) or not latest.get("recommendation_selected"):
        return DemandedPrefetchProbe(None, "absent", False, None)
    event_id = str(latest.get("event_id") or "")
    revision = int(latest.get("revision") or 0)
    option_index = latest.get("choice_option_index")
    day_index = latest.get("day_index")
    if (
        not event_id
        or not isinstance(option_index, int)
        or not isinstance(day_index, int)
    ):
        return DemandedPrefetchProbe(None, "absent", False, None)

    db = SessionLocal()
    try:
        task = DailyRecommendedPrefetchRepository(db).find_demanded_after_choice(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
            option_index=option_index,
            day_index=day_index,
        )
        if task is None or task.status in {"failed", "invalidated"}:
            return DemandedPrefetchProbe(
                int(task.prefetch_id) if task is not None else None,
                str(task.status) if task is not None else "absent",
                False,
                None,
            )
        task_id = int(task.prefetch_id)
        status = str(task.status)
        payload = (
            task.next_event_json if isinstance(task.next_event_json, dict) else None
        )
        should_recover = status == "queued" or (
            status == "processing"
            and (
                task.lease_expires_at is None
                or task.lease_expires_at <= datetime.utcnow()
            )
        )
    finally:
        db.close()

    if payload is not None and status in {"story_ready", "ready", "consumed"}:
        try:
            event = GameEvent.model_validate(payload)
        except (TypeError, ValueError) as exc:
            invalid_db = SessionLocal()
            try:
                DailyRecommendedPrefetchRepository(invalid_db).invalidate_task(
                    task_id,
                    error_code="invalid_payload",
                    error_message=str(exc),
                )
                invalid_db.commit()
            except Exception:
                invalid_db.rollback()
                logger.exception(
                    "Failed to invalidate malformed demanded prefetch: task=%s",
                    task_id,
                )
            finally:
                invalid_db.close()
            return DemandedPrefetchProbe(task_id, "invalidated", False, None)

        expected_story_date = normalize_daily_timeline(state.timeline)["current_date"]
        if event.story_date != expected_story_date:
            invalid_db = SessionLocal()
            try:
                DailyRecommendedPrefetchRepository(invalid_db).invalidate_task(
                    task_id,
                    error_code="stale_story_date",
                    error_message=(
                        f"expected {expected_story_date}, got {event.story_date}"
                    ),
                )
                invalid_db.commit()
            except Exception:
                invalid_db.rollback()
                logger.exception(
                    "Failed to invalidate wrong-date demanded prefetch: task=%s",
                    task_id,
                )
            finally:
                invalid_db.close()
            return DemandedPrefetchProbe(task_id, "invalidated", False, None)

        promoted = _promote_demanded_prefetch(
            task_id=task_id,
            game_id=game_id,
            game_loop=game_loop,
        )
        if not promoted:
            return DemandedPrefetchProbe(task_id, status, False, None)
        return DemandedPrefetchProbe(task_id, status, False, event)
    if status in {"story_ready", "ready", "consumed"}:
        logger.warning(
            "Ignoring recommended prefetch terminal row without event payload: "
            "task=%s status=%s",
            task_id,
            status,
        )
        return DemandedPrefetchProbe(task_id, status, False, None)

    if should_recover and state is not None:
        projected_state = state.model_copy(deep=True)

        def callback() -> None:
            _run_demanded_prefetch_worker(
                task_id=task_id,
                source_loop=game_loop,
                projected_state=projected_state,
                game_id=game_id,
            )

        if submitter is not None:
            submitter(callback)
        else:
            _get_prefetch_executor().submit(bind_current_context(callback))
    return DemandedPrefetchProbe(task_id, status, True, None)


def _prefetch_story_image(
    *, task_id: int, game_id: int, projected_state: Any, event: GameEvent,
) -> None:
    from config.feature_flags import get_feature

    if not get_feature("daily_recommended_prefetch"):
        return
    try:
        from src.database.models import DailyRecommendedPrefetch, SessionLocal
        from src.services.image.scene_prefetch import DailyScene, PreparedScene, scene_prefetch
        from src.services.image_service import ImageService, get_image_thread_pool

        state = projected_state.model_dump(
            mode="json", include={"character_settings", "player_name", "timeline"},
        )
        settings = state.get("character_settings") or {}
        identity = settings.get("identity")
        name = identity.get("name") if isinstance(identity, dict) else None
        scene = DailyScene(
            game_id=game_id, day_index=int(state["timeline"]["day_index"]),
            story_date=str(event.story_date), story_text=event.event_description,
            character_settings=settings, player_name=state.get("player_name") or name or "主角",
        )

        payload = event.model_dump(mode="json")

        def render() -> Optional[PreparedScene]:
            with SessionLocal() as db:
                task = db.get(DailyRecommendedPrefetch, task_id)
                if (task is None or task.game_id != game_id
                        or task.status not in {"story_ready", "ready", "consumed"}
                        or task.next_event_json != payload):
                    return None
                return ImageService(db).prepare_daily_scene(scene)

        scene_prefetch.submit(scene, get_image_thread_pool(), render)
    except Exception as error:
        emit_diagnostic("prefetch_postprocess", phase="image_enqueue", outcome="failed",
                        error=error, job_id=task_id, game_id=game_id)


def _prefetch_story_voice(
    *,
    task_id: int,
    user_id: int,
    game_id: int,
    projected_state: Any,
    event: GameEvent,
    voice_id: str,
    speed: float,
) -> None:
    from config.feature_flags import get_feature
    from src.api.schemas import ReadingContext, StoryVoiceReadingRequest
    from src.database.models import SessionLocal
    from src.services.minimax_voice_catalog import normalize_story_voice_id
    from src.services.story_voice_reading import (
        StoryVoiceReadingService,
        normalize_text_hash,
    )
    from src.services.story_voice_repository import StoryVoiceReadingRepository

    if not get_feature("daily_recommended_tts_prefetch"):
        return
    db = SessionLocal()
    tts_started = time.monotonic()
    try:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db))
        from src.database.models import StoryCast
        cast = db.get(StoryCast, game_id)
        timeline = projected_state.timeline or {}
        request = StoryVoiceReadingRequest(
            cast_revision=cast.revision if cast and cast.enabled else None,
            context=ReadingContext(
                source_type="recommended_prefetch",
                game_id=game_id,
                week=int(projected_state.week),
                round_number=int(projected_state.current_round),
                stage="event",
                attempt_id=f"recommended-prefetch-{task_id}",
                day_index=int(timeline.get("day_index") or 0),
                story_date=event.story_date,
                text_hash=normalize_text_hash(event.event_description),
                text=event.event_description,
            ),
            voice_id=normalize_story_voice_id(voice_id),
            speed=speed,
            auto_play=False,
        )
        response: Any = service.request_recommended_prefetch(
            user_id, request, projected=projected_state.to_dict() if request.cast_revision is not None else None
        )
        db.commit()
        DailyRecommendedPrefetchRepository(db).attach_tts(
            task_id,
            job_id=response.job_id,
            voice_id=voice_id,
            speed=speed,
            ready=response.status == "ready",
        )
        db.commit()
        if response.status == "queued":
            from src.services.story_voice_worker import submit_story_voice_job

            submit_story_voice_job(user_id, response.job_id)
        logger.info(
            "daily_recommended_prefetch_metric action=tts_submitted task_id=%s "
            "game_id=%s status=%s duration_ms=%s voice_id=%s speed=%s",
            task_id,
            game_id,
            response.status,
            int((time.monotonic() - tts_started) * 1000),
            voice_id,
            speed,
        )
    except Exception as error:
        emit_diagnostic("prefetch_postprocess", phase="voice_enqueue", outcome="failed", error=error,
                        job_id=task_id, user_id=user_id, game_id=game_id)
        db.rollback()
        logger.exception("Recommended narration prefetch failed: task=%s", task_id)
    finally:
        db.close()


def _promote_demanded_prefetch(*, task_id: int, game_id: int, game_loop: Any) -> bool:
    """Promote an in-flight hit after its canonical choice has already committed."""

    from src.database.models import DailyRecommendedPrefetch, SessionLocal
    from src.database.singletons import get_game_db
    from src.game.daily_timeline import normalize_daily_timeline

    db = SessionLocal()
    try:
        task = db.get(DailyRecommendedPrefetch, task_id)
        if (
            task is None
            or not task.demanded
            or task.status not in {"story_ready", "ready", "consumed"}
            or not isinstance(task.next_event_json, dict)
        ):
            return False
        next_event = GameEvent.model_validate(task.next_event_json)
        lock = getattr(game_loop, "_daily_mutation_lock", threading.RLock())
        with lock:
            # Invalidation and promotion share the live game lock. Re-read the
            # row after acquiring it so a waiting promotion cannot resurrect a
            # task that a semantic setting edit just fenced.
            task = db.get(DailyRecommendedPrefetch, task_id, populate_existing=True)
            if (
                task is None
                or not task.demanded
                or task.status not in {"story_ready", "ready", "consumed"}
                or not isinstance(task.next_event_json, dict)
            ):
                return False
            next_event = GameEvent.model_validate(task.next_event_json)
            state = getattr(game_loop, "player_state", None)
            if state is None or game_loop.current_event is not None:
                return False
            history = state.day_history or []
            latest = history[-1] if history else {}
            timeline = state.timeline or {}
            if (
                latest.get("event_id") != task.event_id
                or latest.get("choice_option_index") != task.option_index
                or int(timeline.get("day_index") or -1) != task.day_index + 1
                or next_event.story_date
                != normalize_daily_timeline(timeline)["current_date"]
            ):
                return False
            user_id = int(task.user_id) if task.user_id is not None else None
            state.current_event_data = next_event.model_dump()
            game_loop.current_event = next_event
            if not get_game_db().save_game_progress(game_id, state):
                state.current_event_data = None
                game_loop.current_event = None
                return False
            from src.services.daily_world_projection import (
                enqueue_accepted_daily_world_projection,
            )

            enqueue_accepted_daily_world_projection(game_id, next_event, state)
            try:
                if task.status != "consumed":
                    DailyRecommendedPrefetchRepository(db).consume_task(task_id)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception(
                    "Promoted recommended prefetch bookkeeping failed after save: task=%s",
                    task_id,
                )
    except Exception:
        db.rollback()
        logger.exception("Failed to promote demanded recommended prefetch")
        return False
    finally:
        db.close()

    # A reader who chose while generation was running may receive this event
    # directly from the waiting request, without a new /event subscription.
    # Continue one day ahead only after the live choice was saved.
    try:
        if game_loop.current_event is next_event:
            ensure_daily_recommended_prefetch(
                game_id=game_id, user_id=user_id, game_loop=game_loop,
            )
    except Exception:
        logger.exception("Failed to enqueue the next recommendation after task %s", task_id)
    return True
