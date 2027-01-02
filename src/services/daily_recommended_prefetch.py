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
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

from sqlalchemy.orm import Session

from config.feature_flags import get_feature, use_listening_guide

from src.ai.budgets import NarrativeBudget, length_correction, resolve_daily_round_budget
from src.ai.daily_replay import repeats_daily_story
from src.ai.models import GameEvent
from src.ai.narrative_body import is_plain_narrative
from src.ai.professional_risk import find_unsafe_professional_claims
from src.ai.story_cache import contains_interface_instruction
from src.database.game_repository import current_chapter_length, game_chapter_length
from src.database.query_types import as_sql_condition
from src.game.daily_chapter_length import DailyChapterLength, daily_chapter_length
from src.game.daily_generation_intent import is_complete_daily_event
from src.game.daily_timeline import build_daily_timeline, is_daily_timeline, normalize_daily_timeline
from src.game.daily_writing_history import branch_history, writing_days
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.world_projection_schema import compute_projection_source_hash
from src.services.membership import can_generate, publish_chapter
from src.services.daily_recommended_prefetch_repository import (
    DailyRecommendedPrefetchRepository,
    prefetch_source_hash,
    same_prefetch_source,
)
from src.observability.request_context import bind_current_context
from src.observability.story_policy_shadow import observe_story, shadow_source
from src.observability.story_delivery import delivery_scope
from src.observability.diagnostics import diagnostic_context, emit_diagnostic

if TYPE_CHECKING:
    from src.database.models import DailyRecommendedPrefetch, Game

logger = logging.getLogger(__name__)
_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


@dataclass(frozen=True)
class ChoicePrefetchResolution:
    task_id: Optional[int]
    fingerprint: str
    recommended_selected: bool
    next_event: Optional[GameEvent]
    game_id: int = 0
    event_id: str = ""
    revision: int = 0
    invalid_reason: Optional[str] = None
    listen: bool = False


@dataclass(frozen=True)
class DemandedPrefetchProbe:
    task_id: Optional[int]
    status: str
    pending: bool
    event: Optional[GameEvent]


def _with_current_length(db: Session, game_id: int, state: Any, language: str) -> Any:
    """A settings change can be newer than both the live loop and the last saved chapter."""
    length = daily_chapter_length(state, language)
    if length is None:
        return state
    current = current_chapter_length(db, game_id)
    if length == current:
        return state
    if isinstance(state, dict):
        return dict(state, daily_chapter_length=current)
    return state.model_copy(update={"daily_chapter_length": current})


def _listening_writer() -> str:
    if use_listening_guide():
        return "daily-listen-v3"
    return "daily-listen-v2" if get_feature("daily_choice_payoff") else "daily-listen-v1"


def _prefetch_source(story: str, options: list[Any], *, listen: bool = False) -> str:
    digest = compute_projection_source_hash(story, options)
    if get_feature("daily_choice_payoff"):
        digest = hashlib.sha256(("choice-payoff-v5:" + digest).encode()).hexdigest()
    if listen:
        digest = hashlib.sha256((_listening_writer() + ":" + digest).encode()).hexdigest()
    return digest


def canonical_prefetch_fingerprint(
    state: Any, event: GameEvent, *, language: str = "zh",
) -> str:
    """Hash source state and event for provenance and drift diagnostics."""

    if hasattr(state, "model_dump"):
        state_data = state.model_dump(mode="json")
    elif isinstance(state, dict):
        state_data = dict(state)
    else:
        raise TypeError("unsupported_player_state")
    state_data.pop("resume_view", None)
    state_data.pop("scene_versions", None)
    # PlayerState excludes this game-level setting from model_dump. Normalize
    # serialized inputs the same way and keep the original standard digest.
    state_data.pop("daily_chapter_length", None)
    listen = daily_chapter_length(state, language) == "listen"
    payload = {
        "state": state_data,
        "event": event.model_dump(mode="json"),
    }
    if get_feature("daily_choice_payoff"):
        # Also separate legacy ready rows, which carry only the whole-state digest.
        payload["writer"] = "choice-payoff-v5"
    if listen:
        payload["chapter_length"] = _listening_writer()
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    # The existing 128-character column holds two SHA-256 digests. Only the
    # first must survive background updates. The second retains the legacy
    # whole-state digest for drift diagnostics and exact legacy ready hits.
    source = _prefetch_source(event.event_description, event.options, listen=listen)
    return source + hashlib.sha256(encoded).hexdigest()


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


def _read_cached_event(
    task: Any, *, expected_date: str, language: str, quality_level: str, history: Any,
    state: Any = None, before_choice: bool = False, source_story: str = "",
) -> tuple[Optional[GameEvent], Optional[str]]:
    """Recheck the deliverable without running any generation or editorial pass."""
    payload = task.next_event_json
    # GameEvent supplies defaults for newly generated events. A cached event
    # must already have its own identity before it can enter a saved game.
    if not isinstance(payload, dict) or not {"event_id", "revision"} <= payload.keys():
        return None, "invalid_payload"
    try:
        event = GameEvent.model_validate(payload, strict=True)
    except (TypeError, ValueError):
        return None, "invalid_payload"
    if (
        not event.event_id.strip()
        or event.event_id == task.event_id
        or event.revision != 1
        or any(isinstance(day, dict) and day.get("event_id") == event.event_id for day in history or ())
        or not is_complete_daily_event(event)
    ):
        return None, "invalid_payload"

    def observe_body(action: str, budget: Optional[NarrativeBudget] = None) -> None:
        observe_story(
            event.event_description, entry="prefetch", phase="cache_read", language=language,
            quality=quality_level, old_action=action, budget=budget,
            prefetch_state=state, before_choice=before_choice,
            state={"timeline": {"version": 2, "current_date": expected_date}},
        )

    if not is_plain_narrative(event.event_description):
        observe_body("reject")
        return None, "invalid_payload"
    if event.story_date != expected_date:
        return None, "stale_story_date"
    story = event.event_description
    grade = getattr(quality_level, "value", quality_level)
    budget = resolve_daily_round_budget(state, grade, language)
    if length_correction(story, budget):
        observe_body("reject", budget)
        return None, "story_too_long"
    fields = [story, *(option.text for option in event.options)]
    if not all(any(ch.isalnum() for ch in text) for text in fields):
        return None, "invalid_payload"
    fields.extend(option.transition_text for option in event.options if option.transition_text)
    for index, text in enumerate(fields):
        if contains_interface_instruction(text) or find_unsafe_professional_claims(text):
            # An invalid option or transition is not a rejected story.
            if index == 0:
                observe_body("reject", budget)
            return None, "unsafe_content"
    if repeats_daily_story(story, state, source_story=source_story):
        observe_body("reject", budget)
        return None, "repeated_content"
    observe_body("accept", budget)
    return event, None


def resolve_choice_prefetch(
    repository: DailyRecommendedPrefetchRepository,
    *,
    game_id: int,
    state: Any,
    event: GameEvent,
    option_index: int,
    language: str = "zh",
    quality_level: str = "expert",
) -> ChoicePrefetchResolution:
    """Read a speculative candidate without acting on an uncommitted choice."""
    state = _with_current_length(repository.db, game_id, state, language)
    fingerprint = canonical_prefetch_fingerprint(state, event, language=language)
    timeline = normalize_daily_timeline(state["timeline"] if isinstance(state, dict) else state.timeline)
    recommended = [i for i, option in enumerate(event.options) if option.likely_choice]
    if recommended != [option_index]:
        return ChoicePrefetchResolution(
            None, fingerprint, False, None, game_id, event.event_id, event.revision,
        )

    task = repository.find_active_by_identity(
        game_id=game_id,
        event_id=event.event_id,
        revision=event.revision,
        day_index=timeline["day_index"],
        option_index=option_index,
    )
    next_event = None
    invalid_reason = None
    if task is not None:
        ready = task.status in {"story_ready", "ready"}
        if not same_prefetch_source(task, fingerprint):
            invalid_reason = "source_mismatch"
        elif ready:
            following = build_daily_timeline(
                start_date=timeline["start_date"], day_index=timeline["day_index"] + 1,
            )
            next_event, invalid_reason = _read_cached_event(
                task, expected_date=following["current_date"], language=language, quality_level=quality_level,
                history=state.get("day_history") if isinstance(state, dict) else state.day_history,
                state=state, before_choice=True, source_story=event.event_description,
            )
    fallback_reason = invalid_reason or (
        "identity_miss" if task is None else "prefetch_pending" if next_event is None else "none"
    )
    logger.info(
        "daily_recommended_prefetch_metric action=choice selected=true "
        "hit=%s identity_hit=%s state_drift=%s status=%s "
        "fallback_reason=%s game_id=%s event_id=%s option_index=%s",
        str(next_event is not None).lower(),
        str(task is not None).lower(),
        str(task is not None and task.state_fingerprint != fingerprint).lower(),
        getattr(task, "status", "absent"),
        fallback_reason,
        game_id,
        event.event_id,
        option_index,
    )
    return ChoicePrefetchResolution(
        task_id=int(task.prefetch_id) if task is not None else None,
        fingerprint=str(task.state_fingerprint) if task is not None else fingerprint,
        recommended_selected=True,
        next_event=next_event,
        game_id=game_id,
        event_id=event.event_id,
        revision=event.revision,
        invalid_reason=invalid_reason,
        listen=daily_chapter_length(state, language) == "listen",
    )


def resolve_choice_prefetch_for_game(
    *, game_id: int, game_loop: Any, option_index: int
) -> ChoicePrefetchResolution:
    """Read the candidate for this live game's current source version."""
    from src.database.models import SessionLocal

    event = game_loop.current_event
    state = game_loop.player_state
    if event is None or state is None or getattr(game_loop, "game_id", game_id) != game_id:
        return ChoicePrefetchResolution(None, "", False, None)
    with SessionLocal() as db:
        return resolve_choice_prefetch(
            DailyRecommendedPrefetchRepository(db),
            game_id=game_id,
            state=state,
            event=event,
            option_index=option_index,
            language=getattr(game_loop, "language", "zh"),
            quality_level=getattr(game_loop, "quality_level", "expert"),
        )


def consume_ready_prefetch(
    db: Session, resolution: ChoicePrefetchResolution, *, demanded: bool = False,
) -> bool:
    """Consume exactly the validated candidate in the canonical write transaction."""
    from src.database.models import DailyRecommendedPrefetch

    if resolution.task_id is None or resolution.next_event is None:
        return False
    # The canonical save holds the Game lock here. Recheck after the earlier
    # read transaction, even when a settings change created no GameState row.
    if resolution.listen != (current_chapter_length(db, resolution.game_id) == "listen"):
        return False
    row = db.get(DailyRecommendedPrefetch, resolution.task_id, with_for_update=True)
    if (
        row is None or row.status not in {"story_ready", "ready"}
        or (demanded and not row.demanded)
        or (int(row.game_id), str(row.event_id), int(row.revision), str(row.state_fingerprint))
        != (resolution.game_id, resolution.event_id, resolution.revision, resolution.fingerprint)
    ):
        return False
    try:
        if GameEvent.model_validate(row.next_event_json, strict=True) != resolution.next_event:
            return False
    except (TypeError, ValueError):
        return False
    if not DailyRecommendedPrefetchRepository(db).consume_task(resolution.task_id):
        return False
    publish_chapter(db, resolution.game_id, resolution.next_event.event_id)
    return True


def finalize_choice_prefetch(resolution: ChoicePrefetchResolution) -> None:
    """Only a committed selection can consume, demand or cancel its job."""
    from src.database.models import DailyRecommendedPrefetch, SessionLocal

    if not resolution.recommended_selected:
        if resolution.event_id:
            invalidate_daily_recommended_prefetch_for_event(
                game_id=resolution.game_id, event_id=resolution.event_id, revision=resolution.revision,
            )
        return
    if resolution.task_id is None:
        return
    with SessionLocal.begin() as db:
        task = db.get(DailyRecommendedPrefetch, resolution.task_id, with_for_update=True)
        if (task is None or task.state_fingerprint != resolution.fingerprint
                or task.status not in {"queued", "processing", "story_ready", "ready"}):
            return
        repository = DailyRecommendedPrefetchRepository(db)
        if resolution.invalid_reason or resolution.listen != (current_chapter_length(db, resolution.game_id) == "listen"):
            repository.invalidate_task(resolution.task_id, error_code=resolution.invalid_reason or "source_mismatch")
        elif resolution.next_event is not None:
            repository.consume_task(resolution.task_id)
        else:
            # This job may have become ready while the canonical save ran.
            # The worker or the next /event request can now promote it.
            setattr(task, "demanded", True)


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
    try:
        with SessionLocal.begin() as db:
            return DailyRecommendedPrefetchRepository(db).invalidate_event(
                game_id=game_id, event_id=event_id, revision=revision,
            )
    except Exception:
        logger.exception("Failed to invalidate daily recommended prefetch")
        return 0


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
    from src.database.state_repository import StaleGameState
    from src.game.weekly_choices import weekly_slot_blocked

    if not get_feature("daily_recommended_prefetch"):
        return None
    cleanup_expired_daily_recommended_prefetch()
    with getattr(game_loop, "_daily_mutation_lock", None) or threading.RLock():
        state = getattr(game_loop, "player_state", None)
        event = getattr(game_loop, "current_event", None)
        if (
            getattr(game_loop, "game_id", game_id) != game_id
            or state is None or not is_daily_timeline(state)
            or weekly_slot_blocked(state)
            or event is None or not event.event_id.strip() or not is_complete_daily_event(event)
        ):
            return None
        timeline = normalize_daily_timeline(state.timeline)
        if event.story_date != timeline["current_date"]:
            return None
        state = state.model_copy(deep=True)
        event = event.model_copy(deep=True)
        language = str(getattr(game_loop, "language", "zh") or "zh")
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
    db = SessionLocal()
    try:
        state = _with_current_length(db, game_id, state, language)
        fingerprint = canonical_prefetch_fingerprint(state, event, language=language)

        def current_source(game: Optional[Game]) -> bool:
            # Only an unbound in-memory menu can lack a persisted game.
            if game is None:
                return (
                    getattr(game_loop, "game_id", None) is None and state.current_event_data is None
                    and state._loaded_weekly_slot is None and state.projected_weekly_slot is None
                    and not (state.scene_versions or {}).get("pending_weekly")
                )
            if game.user_id is not None and not can_generate(db, int(game.user_id)):
                return False
            # Rebuild the source half under the game lock. It includes the
            # current chapter length and the choice-payoff writer version.
            source = _prefetch_source(
                event.event_description, event.options, listen=game_chapter_length(game) == "listen",
            )
            return source == prefetch_source_hash(fingerprint) and _matches_open_source(
                _latest_source(db, game_id), state, event, int(timeline["day_index"]),
            )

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
            source_guard=current_source,
        )
        task_id = int(task.prefetch_id)
        saved_voice_id = str(task.voice_id) if task.voice_id is not None else None
        saved_voice_speed = (
            float(task.voice_speed) if task.voice_speed is not None else None
        )
        saved_status = str(task.status)
        db.commit()
    except StaleGameState:
        db.rollback()
        return None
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
            snapshot_state=state,
            snapshot_event=event,
            option_index=recommended[0],
            language=language,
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
    with shadow_source("prefetch"):
        event = speculative_loop.generate_round_event(
            session=None,
            operation_id="daily-recommended-prefetch",
        )
    if event is None:
        raise RuntimeError("recommended_prefetch_returned_no_event")
    return event


def _validate_prefetch_event_date(
    state: Any, event: GameEvent, *, language: str = "", owner: Any = None,
) -> None:
    """Reject generated events that are not for the projected next day."""

    if not is_plain_narrative(event.event_description):
        observe_story(
            event.event_description, entry="prefetch", phase="cache_write", language=language,
            owner=owner, old_action="reject",
        )
        raise RuntimeError("recommended_prefetch_invalid_body")
    expected_story_date = normalize_daily_timeline(state.timeline)["current_date"]
    if event.story_date != expected_story_date:
        raise RuntimeError(
            "recommended_prefetch_story_date_mismatch: "
            f"expected {expected_story_date}, got {event.story_date}"
        )
    language = language or getattr(owner, "language", "zh")
    budget = None
    if daily_chapter_length(state, language) is not None:
        quality = getattr(owner, "quality_level", "expert")
        budget = resolve_daily_round_budget(state, getattr(quality, "value", quality), language)
        if length_correction(event.event_description, budget):
            observe_story(
                event.event_description, entry="prefetch", phase="cache_write", language=language,
                owner=owner, old_action="reject", prefetch_state=state, budget=budget,
            )
            raise RuntimeError("recommended_prefetch_story_too_long")
    if repeats_daily_story(event.event_description, state):
        raise RuntimeError("recommended_prefetch_repeated_content")
    observe_story(
        event.event_description, entry="prefetch", phase="cache_write", language=language,
        owner=owner, old_action="accept", prefetch_state=state, budget=budget,
        state={"timeline": {"version": 2, "current_date": expected_story_date}},
    )


def _run_prefetch_task(worker: Callable[..., None], **kwargs: Any) -> None:
    task_id = kwargs["task_id"]
    with diagnostic_context(game_id=kwargs["game_id"], user_id=kwargs.get("user_id"),
                            job_id=task_id, job_type="daily_recommended_prefetch",
                            operation_id=f"daily-prefetch:{task_id}", attempt_id=uuid.uuid4().hex):
        emit_diagnostic("prefetch_operation", phase="claim", outcome="started")
        try:
            entry = "demanded_prefetch" if worker is _run_demanded_prefetch_worker_impl else "prefetch"
            with delivery_scope(kwargs.get("source_loop"), entry):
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


def _latest_source(db: Session, game_id: int) -> Optional[dict[str, Any]]:
    from src.database.models import GameState

    saved = (
        db.query(GameState.state_json)
        .filter(GameState.game_id == game_id)
        .order_by(GameState.state_id.desc())
        .limit(1).scalar()
    )
    return saved if isinstance(saved, dict) else None


def _matches_open_source(
    saved: Optional[dict[str, Any]], state: Any, event: GameEvent, day: int,
) -> bool:
    from src.game.round.daily_choice_processor import matches_daily_source
    from src.game.state import PlayerState
    from src.game.weekly_choices import weekly_slot_blocked

    if not saved or saved.get("save_branch") != state.save_branch:
        return False
    if not is_daily_timeline(saved):
        from src.game.pending_weekly_scene import pending_weekly_scene

        # First load has no saved calendar yet. Rebuild the original projection
        # at enqueue, claim and publication, including any newly recorded answer.
        marker = pending_weekly_scene({"timeline": state.timeline, "scene_versions": state.scene_versions})
        raw = saved.get("current_event_data")
        if (
            marker is None or marker.day_index != day or saved.get("day_history")
            or not isinstance(raw, dict) or raw.get("event_id") != event.event_id
            or type(raw.get("revision")) is not int or not marker.loaded_from(state, saved)
        ):
            return False
        source = PlayerState.from_dict(saved)
        return (
            source._loaded_weekly_slot == marker.physical and not weekly_slot_blocked(source)
            and source.current_event_data == state.current_event_data and source.resume_view == state.resume_view
            and source.day_history == state.day_history and source.round_history == state.round_history
            and matches_daily_source(source.to_dict(), event, day)
        )
    if not matches_daily_source(saved, event, day):
        return False
    marker = (saved.get("scene_versions") or {}).get("pending_weekly")
    return marker == (state.scene_versions or {}).get("pending_weekly") and (
        not (marker or saved.get("projected_weekly_slot")) or not weekly_slot_blocked(PlayerState.from_dict(saved))
    )


def _worker_has_source(
    db: Session, task: DailyRecommendedPrefetch, game: Optional[Game],
    state: Any, event: Optional[GameEvent], *, length: Optional[DailyChapterLength],
) -> bool:
    # The preference can change without creating a new chapter snapshot.
    if game is None or game_chapter_length(game) != (length or "standard"):
        return False
    if game.user_id is not None and not can_generate(db, int(game.user_id)):
        return False
    listen = length == "listen"
    saved = _latest_source(db, int(task.game_id))
    if saved is None or saved.get("save_branch") != state.save_branch:
        return False
    # The choice may have committed while this job was waiting for a worker.
    if saved.get("current_event_data") is None:
        return _matches_committed_source(
            task, saved.get("day_history"), saved.get("timeline"), saved, listen=listen
        )
    if event is None:
        return False
    source = prefetch_source_hash(str(task.state_fingerprint))
    if (source is not None or listen) and source != _prefetch_source(
        event.event_description, event.options, listen=listen,
    ):
        return False
    return _matches_open_source(saved, state, event, int(task.day_index))


def _claim_if_current(
    db: Session, task_id: int, game_id: int, state: Any, event: Optional[GameEvent],
    *, length: Optional[DailyChapterLength],
) -> tuple[Optional[str], Optional[DailyRecommendedPrefetch]]:
    from src.database.models import DailyRecommendedPrefetch, Game

    repo = DailyRecommendedPrefetchRepository(db)
    token = repo.claim(task_id)
    if token is None:
        return None, None
    task = db.get(DailyRecommendedPrefetch, task_id)
    if task is None or task.game_id != game_id or task.lease_token != token:
        # Roll back the claim without cancelling a different owner's job.
        raise ValueError("prefetch_claim_mismatch")
    if not _worker_has_source(db, task, db.get(Game, game_id), state, event, length=length):
        repo.invalidate_task(task_id, error_code="source_mismatch")
        return None, None
    return token, task


def _publish_if_current(
    task_id: int, token: str, game_id: int, state: Any, event: Optional[GameEvent], candidate: GameEvent,
    *, length: Optional[DailyChapterLength],
) -> bool:
    """Serialize the final source check with saves. A stale worker cannot invalidate a newer lease."""
    from src.database.models import DailyRecommendedPrefetch, SessionLocal
    from src.database.state_repository import StateRepository

    with SessionLocal.begin() as db:
        game = StateRepository._lock_game_for_projection_merge(db, game_id)
        task = db.get(DailyRecommendedPrefetch, task_id, with_for_update=True)
        if task is None or task.game_id != game_id or task.status != "processing" or task.lease_token != token:
            return False
        repo = DailyRecommendedPrefetchRepository(db)
        if not _worker_has_source(db, task, game, state, event, length=length):
            repo.invalidate_task(task_id, error_code="source_mismatch")
            return False
        return repo.mark_story_ready(task_id, token, candidate.model_dump(mode="json"))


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
        length = daily_chapter_length(snapshot_state, language)
        token, _ = _claim_if_current(
            claim_db, task_id, game_id, snapshot_state, snapshot_event, length=length,
        )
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
        _validate_prefetch_event_date(
            projection.state, next_event, language=language, owner=source_loop,
        )
        emit_diagnostic("prefetch_operation", phase=phase, outcome="passed", user_id=user_id)
        phase = "save"
        stored = _publish_if_current(
            task_id, token, game_id, snapshot_state, snapshot_event, next_event, length=length,
        )
        if not stored:
            emit_diagnostic("prefetch_operation", phase="save", outcome="stale", persisted=False, user_id=user_id)
            return
        emit_diagnostic("prefetch_operation", phase="save", outcome="completed", persisted=True, user_id=user_id)
        logger.info(
            "daily_recommended_prefetch_metric action=story_ready task_id=%s "
            "game_id=%s duration_ms=%s",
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

    from src.database.models import SessionLocal

    claim_db = SessionLocal()
    try:
        language = str(getattr(source_loop, "language", "zh") or "zh")
        length = daily_chapter_length(projected_state, language)
        token, task = _claim_if_current(
            claim_db, task_id, game_id, projected_state, None, length=length,
        )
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
            _validate_prefetch_event_date(
                projected_state, next_event, language=language, owner=source_loop,
            )
            emit_diagnostic("prefetch_operation", phase=phase, outcome="passed", user_id=user_id)
            phase = "save"
            stored = _publish_if_current(task_id, token, game_id, projected_state, None, next_event, length=length)
            if not stored:
                emit_diagnostic("prefetch_operation", phase="save", outcome="stale", persisted=False, user_id=user_id)
                return
            emit_diagnostic("prefetch_operation", phase="save", outcome="completed", persisted=True, user_id=user_id)
            logger.info(
                "daily_recommended_prefetch_metric action=story_ready task_id=%s "
                "game_id=%s duration_ms=%s recovered=true",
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


def _matches_committed_source(
    task: Any, history: Any, timeline: Any, state: Any = None, *, listen: bool = False,
) -> bool:
    """Check the settled branch, including the body behind the selected index."""
    guarded = get_feature("daily_choice_payoff")
    if guarded:
        history = branch_history(history, state)
    if not history or not isinstance(history[-1], dict) or not isinstance(timeline, dict):
        return False
    latest = history[-1]
    options = latest.get("options")
    index = task.option_index
    if guarded and (
        latest.get("status", "committed") != "committed"
        or not all(type(number) is int for number in (
            index, task.day_index, task.revision, timeline.get("day_index"),
            latest.get("choice_option_index"), latest.get("day_index"), latest.get("revision"),
        ))
    ):
        return False
    if (
        latest.get("event_id") != task.event_id
        or latest.get("revision") != task.revision
        or latest.get("day_index") != task.day_index
        or latest.get("choice_option_index") != index
        or not latest.get("recommendation_selected")
        or not isinstance(options, list)
        or not 0 <= index < len(options)
        or not isinstance(options[index], dict)
        or not options[index].get("likely_choice")
        or latest.get("choice") != options[index].get("text")
        or timeline.get("day_index") != task.day_index + 1
    ):
        return False
    if guarded and not any(
        day["day_index"] == task.day_index and day.get("event_id") == task.event_id
        and day.get("revision") == task.revision and day.get("choice") == latest.get("choice")
        for day in writing_days(timeline, history, state)
    ):
        return False
    source = build_daily_timeline(start_date=timeline["start_date"], day_index=task.day_index)
    return (
        latest.get("story_date") == source["current_date"]
        and prefetch_source_hash(str(task.state_fingerprint))
        == _prefetch_source(str(latest.get("event_description") or ""), options, listen=listen)
    )


def _candidate_after_choice(
    task: Any, game_loop: Any, *, state: Any = None,
) -> tuple[Optional[GameEvent], Optional[str]]:
    if state is None:
        state = game_loop.player_state
    listen = daily_chapter_length(state, getattr(game_loop, "language", "zh")) == "listen"
    if not _matches_committed_source(task, state.day_history, state.timeline, state, listen=listen):
        return None, "source_mismatch"
    if task.status not in {"story_ready", "ready"}:
        return None, None
    return _read_cached_event(
        task, expected_date=normalize_daily_timeline(state.timeline)["current_date"],
        history=state.day_history, state=state,
        language=getattr(game_loop, "language", "zh"),
        quality_level=getattr(game_loop, "quality_level", "expert"),
    )


def probe_demanded_prefetch(
    *,
    game_id: int,
    game_loop: Any,
    submitter: Optional[Callable[[Callable[[], None]], Any]] = None,
) -> DemandedPrefetchProbe:
    """Join the speculative job selected by the latest committed daily choice."""

    from src.database.models import SessionLocal
    state = getattr(game_loop, "player_state", None)
    history = getattr(state, "day_history", None) or []
    if get_feature("daily_choice_payoff"):
        history = branch_history(history, state)
    latest = history[-1] if history else None
    if (getattr(game_loop, "game_id", game_id) != game_id
            or getattr(game_loop, "current_event", None) is not None
            or getattr(state, "current_event_data", None) is not None):
        return DemandedPrefetchProbe(None, "absent", False, None)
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
        if task is None or task.status in {"failed", "invalidated", "consumed"}:
            return DemandedPrefetchProbe(
                int(task.prefetch_id) if task is not None else None,
                str(task.status) if task is not None else "absent",
                False,
                None,
            )
        task_id = int(task.prefetch_id)
        status = str(task.status)
        state = _with_current_length(db, game_id, state, getattr(game_loop, "language", "zh"))
        candidate, reason = _candidate_after_choice(task, game_loop, state=state)
        if reason:
            try:
                DailyRecommendedPrefetchRepository(db).invalidate_task(task_id, error_code=reason)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("Failed to invalidate rejected prefetch: task=%s", task_id)
            return DemandedPrefetchProbe(task_id, "invalidated", False, None)
        should_recover = status == "queued" or (
            status == "processing"
            and (
                task.lease_expires_at is None
                or task.lease_expires_at <= datetime.utcnow()
            )
        )
    finally:
        db.close()

    if candidate is not None:
        promoted = _promote_demanded_prefetch(
            task_id=task_id, game_id=game_id, game_loop=game_loop,
        )
        # Only the event installed under the mutation lock may be replayed.
        return DemandedPrefetchProbe(task_id, status, False, game_loop.current_event if promoted else None)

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

            submit_story_voice_job(user_id, response.job_id, prefetch=True)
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

    from src.database.models import DailyRecommendedPrefetch, GameState, SessionLocal
    from src.database.singletons import get_game_db
    from src.database.state_repository import StaleGameState
    from src.game.state import PlayerState
    from src.services.daily_world_projection import enqueue_accepted_daily_world_projection

    db = SessionLocal()
    try:
        with getattr(game_loop, "_daily_mutation_lock", None) or threading.RLock():
            # Start the read transaction only after acquiring the lock. A worker
            # waiting on a failed choice or replacement must see its outcome.
            task = db.get(DailyRecommendedPrefetch, task_id)
            state = getattr(game_loop, "player_state", None)
            if (
                task is None or task.game_id != game_id
                or getattr(game_loop, "game_id", game_id) != game_id
                or not task.demanded or task.status not in {"story_ready", "ready"}
                or state is None or game_loop.current_event is not None
                or state.current_event_data is not None
            ):
                return False
            language = getattr(game_loop, "language", "zh")
            current = _with_current_length(db, game_id, state, language)
            listen = daily_chapter_length(current, language) == "listen"
            next_event, reason = _candidate_after_choice(task, game_loop, state=current)
            if next_event is None:
                DailyRecommendedPrefetchRepository(db).invalidate_task(task_id, error_code=reason)
                db.commit()
                return False

            # A worker can outlive its original loop after a reload or rewind.
            # Its private lock cannot make that detached loop authoritative.
            latest = (
                db.query(GameState.state_id, GameState.state_json)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )
            if latest is None:
                return False
            state_id, saved = latest
            if (
                not isinstance(saved, dict)
                or saved.get("current_event_data") is not None
                or (
                    get_feature("daily_choice_payoff")
                    and saved.get("save_branch") != getattr(state, "save_branch", None)
                )
                or not _matches_committed_source(
                    task, saved.get("day_history"), saved.get("timeline"), saved, listen=listen
                )
            ):
                return False
            user_id = int(task.user_id) if task.user_id is not None else None
            staged = PlayerState.from_dict(saved)
            resolution = ChoicePrefetchResolution(
                task_id, str(task.state_fingerprint), True, next_event, game_id,
                str(task.event_id), int(task.revision), listen=listen,
            )
            # Release the read transaction before taking the write lock.
            db.rollback()
            staged.current_event_data = next_event.model_dump()
            if not get_game_db().save_game_progress(
                game_id, staged, expected_state_id=state_id,
                snapshot_guard=lambda session: consume_ready_prefetch(session, resolution, demanded=True),
            ):
                return False
            for field_name in type(state).model_fields:
                setattr(state, field_name, getattr(staged, field_name))
            game_loop.current_event = next_event
            try:
                enqueue_accepted_daily_world_projection(game_id, next_event, state)
            except Exception:
                logger.exception("Failed to enqueue projection after prefetch save: task=%s", task_id)
    except StaleGameState:
        return False
    except Exception as error:
        db.rollback()
        logger.warning("Prefetch promotion failed task=%s error_type=%s", task_id, type(error).__name__)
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
