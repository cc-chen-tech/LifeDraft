"""SSE streaming utilities for gameplay endpoints.

This module provides reusable SSE (Server-Sent Events) streaming functions
for event generation and choice processing.
"""

import asyncio
import copy
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import RLock
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Coroutine, Dict, Iterator, List, Optional
from weakref import WeakValueDictionary

from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError

from config.settings import settings
from src.ai.models import EventOption, GameEvent
from src.ai.story_exceptions import (
    build_generation_failure, CurrentStoryRetained, GenerationFailureCode,
    StoryGenerationFailure, StoryRewriteFailure,
)
from src.game.story_edit import (
    InvalidStoryEdit,
    StoryEdit,
    StoryEditConflict,
    require_source_event,
    require_source_snapshot,
    story_source_digest,
)
from src.observability.diagnostics import diagnostic_context, emit_diagnostic
from src.api.deps import get_db
from src.api.services.chapter_access import ends_story
from src.database.models import Game
from src.services.membership import QuotaExhausted, can_generate
from src.api.services.event_generation_operation import (
    EventGenerationConflict,
    EventGenerationKey,
    EventGenerationOperation,
    StaleRegeneration,
)
from src.api.services.generation_snapshot import (
    STALE,
    ChapterLengthChanged,
    GenerationSnapshot,
    private_generation,
    story_commit_owner,
    require_current_event,
)
from src.api.services.regeneration_receipts import fail_receipt, keep_reservation, reserve_or_replay
from src.database.state_repository import StaleGameState
from src.api.session_store import session_store
from src.api.services.session_service import (
    StoryDeliveryUnavailable, discard_rewound_session, regeneration_replay_only, story_delivery,
)
from src.api.services.weekly_choice import WeeklyChoice, saved_weekly_result, settle_weekly_choice
from src.game.daily_chapter_length import daily_chapter_length
from src.game.daily_timeline import is_daily_timeline
from src.game.story_scene_version import mark_scene_replacement
from src.services.image.scene_source import SceneVersionConflict, saved_scene_state, scene_source
from src.observability.request_context import bind_current_context
from src.observability.story_delivery import (
    SubscriberWait, delivery_scope, model_phase, note_existing, operation_source,
)

logger = logging.getLogger(__name__)

# SSE 流超时配置（必须小于 Nginx proxy_read_timeout）
SSE_STREAM_TIMEOUT = 330
# 心跳间隔（秒），防止 Nginx 空闲超时断连
HEARTBEAT_INTERVAL = 5

# Gameplay execution pools. Story work has a dedicated lane; optional media and
# prefetch work must never consume its workers.
_sse_thread_pool: Optional[ThreadPoolExecutor] = None
_background_thread_pool: Optional[ThreadPoolExecutor] = None
_thread_pool_lock = RLock()
_background_jobs_enabled = True

# P0-并发修复：同一 game 的状态变更入口（事件生成/选择/重生成/改写）此前互不协调，
# 多个 SSE worker 可能同时改写同一个 player_state/current_event。
# 用 per-game 锁串行化这些入口；WeakValueDictionary 保证锁随 game 引用消失自动回收。
_game_state_locks: "WeakValueDictionary[int, threading.Lock]" = WeakValueDictionary()
_game_state_locks_guard = threading.Lock()


def _get_game_state_lock(game_id: int) -> threading.Lock:
    """Return the per-game lock serializing all state-mutating generation paths."""
    with _game_state_locks_guard:
        lock = _game_state_locks.get(game_id)
        if lock is None:
            lock = threading.Lock()
            _game_state_locks[game_id] = lock
        return lock


def invalidate_daily_media_after_event_replacement(game_loop: Any, game_id: int) -> None:
    """Best-effort cleanup only. The durable source key already hides the previous version."""
    from src.database.models import SceneImage, SessionLocal

    state = game_loop.player_state
    if not is_daily_timeline(state):
        return
    day = int(state.timeline["day_index"])
    try:
        with SessionLocal() as db:
            saved = saved_scene_state(db, game_id, lock=True)
            source = scene_source(saved, day // 7, day)
            if source.key is None or source.allow_legacy:
                return
            db.query(SceneImage).filter(
                SceneImage.game_id == game_id,
                SceneImage.week == day // 7,
                SceneImage.round_number == day,
                or_(SceneImage.source_key.is_(None), SceneImage.source_key != source.key),
            ).delete(synchronize_session=False)
            db.commit()
    except Exception as exc:
        emit_diagnostic("story_postprocess", phase="media_cleanup", game_id=game_id,
                        outcome="failed", error=exc)


@dataclass(frozen=True)
class RoundIllustrationJob:
    """Immutable event context used by a delayed scene-generation task."""

    game_id: int
    week: int
    round_number: int
    stage: str
    story_text: str
    character_settings: Dict[str, Any]
    player_name: str
    world_model_data: Dict[str, Any]
    established_facts: List[Dict[str, Any]]
    expected_branch: Optional[str] = None


def _get_sse_thread_pool() -> ThreadPoolExecutor:
    global _sse_thread_pool
    with _thread_pool_lock:
        if _sse_thread_pool is None:
            _sse_thread_pool = ThreadPoolExecutor(
                max_workers=20, thread_name_prefix="sse-worker"
            )
        return _sse_thread_pool


# Public alias for contract tests
get_sse_thread_pool = _get_sse_thread_pool


def _get_background_thread_pool() -> ThreadPoolExecutor:
    """Return the bounded pool for non-critical media and prefetch work."""
    global _background_thread_pool
    with _thread_pool_lock:
        if not _background_jobs_enabled:
            raise RuntimeError(
                "Background jobs are disabled during application shutdown"
            )
        if _background_thread_pool is None:
            _background_thread_pool = ThreadPoolExecutor(
                max_workers=4,
                thread_name_prefix="background-worker",
            )
        return _background_thread_pool


# Public alias for contract tests
get_background_thread_pool = _get_background_thread_pool


def submit_background_job(job_name: str, callback: Callable[[], None]) -> bool:
    """Submit optional work unless FastAPI shutdown has stopped media admission."""
    with _thread_pool_lock:
        if not _background_jobs_enabled:
            logger.info("Skipping background job during shutdown: %s", job_name)
            return False
        try:
            _get_background_thread_pool().submit(bind_current_context(callback))
        except RuntimeError:
            logger.info("Skipping unavailable background job: %s", job_name)
            return False
    return True


def persist_rewritten_current_event(
    game_loop, game_id: int, rewritten_story: str, *,
    rewrite_receipt: Optional[Dict[str, str]] = None,
    options: Optional[List[EventOption]] = None,
    session: Any = None,
) -> None:
    """Only expose weekly prose after its matching snapshot has been committed."""
    original = game_loop.current_event
    if not rewritten_story or original is None:
        return
    state = game_loop.player_state
    staged = state.model_copy(deep=True)
    event = original.model_copy(deep=True)
    event.event_description = rewritten_story
    if options is not None:
        event.options = [option.model_copy(deep=True) for option in options]
    event.delivery_notice = None
    event.revision += 1
    event_data = staged.current_event_data
    if isinstance(event_data, dict):
        # An accepted edit must keep the same identity on the next reload,
        # even when its source predates versioned saves.
        event_data["options"] = [option.model_dump(exclude_none=True) for option in event.options]
        if rewrite_receipt is not None:
            event_data["event_id"] = event.event_id
        if rewrite_receipt is not None or "revision" in event_data:
            event_data["revision"] = event.revision
        if "story_text" in event_data:
            event_data["story_text"] = rewritten_story
        event_data["event_description"] = rewritten_story
        event_data.pop("delivery_notice", None)
    else:
        staged.current_event_data = event.model_dump(exclude_none=True)
    mark_scene_replacement(staged)
    staged.last_story_rewrite = rewrite_receipt
    if not get_db().save_game_progress(
        game_id, staged, expected_event=original,
        commit_guard=story_commit_owner(game_loop, session, game_id),
    ):
        raise StoryGenerationFailure(
            "story_edit_persistence_failed", failure_code=GenerationFailureCode.PERSISTENCE_FAILED
        )
    for field_name in type(staged).model_fields:
        setattr(state, field_name, getattr(staged, field_name))
    game_loop.current_event = event


def shutdown_sse_thread_pool(
    wait: bool = True, prevent_new_background_jobs: bool = False
) -> None:
    """Close gameplay executors and optionally stop media admission permanently."""
    global _sse_thread_pool, _background_thread_pool, _background_jobs_enabled
    with _thread_pool_lock:
        if prevent_new_background_jobs:
            _background_jobs_enabled = False
        story_pool = _sse_thread_pool
        background_pool = _background_thread_pool
        _sse_thread_pool = None
        _background_thread_pool = None

    for pool in (story_pool, background_pool):
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=not wait)
    from src.services.daily_recommended_prefetch import (
        shutdown_daily_recommended_prefetch,
    )

    shutdown_daily_recommended_prefetch(wait=wait)


def build_round_illustration_job(
    game_loop, game_id: int, event, stage: str = "event"
) -> Optional[RoundIllustrationJob]:
    """Freeze event data before it can be delayed behind other media work."""
    player_state = getattr(game_loop, "player_state", None)
    story_text = getattr(event, "event_description", "") if event else ""
    if not player_state or not story_text:
        logger.warning(
            "[RoundIllustration] Missing player state or story for game %s", game_id
        )
        return None

    # Daily scenes use prefetch or the scene endpoint. The legacy counters
    # can still point at day zero long after the story has advanced.
    if is_daily_timeline(player_state):
        return None

    return RoundIllustrationJob(
        game_id=game_id,
        week=int(player_state.week),
        round_number=int(player_state.current_round),
        stage=stage,
        story_text=str(story_text),
        character_settings=copy.deepcopy(player_state.character_settings or {}),
        player_name=str(player_state.player_name or "主角"),
        expected_branch=getattr(player_state, "save_branch", None) or "original",
        world_model_data=copy.deepcopy(player_state.world_model_data or {}),
        established_facts=copy.deepcopy(
            getattr(player_state, "established_facts", []) or []
        ),
    )


def _trigger_round_illustration_generation(
    game_loop, game_id: int, event, stage: str = "event"
) -> None:
    """Queue an event-scoped scene job without retaining mutable game state."""
    job = build_round_illustration_job(game_loop, game_id, event, stage)
    if job is None:
        return
    submit_background_job(
        f"round-illustration:{job.game_id}:{job.week}:{job.round_number}:{job.stage}",
        lambda: _generate_round_illustration(job),
    )


def _generate_round_illustration(job: RoundIllustrationJob) -> None:
    """Generate one scene entirely inside its bounded background worker."""
    try:
        from src.ai.image_client import ImageClient
        from src.database.models import Game
        from src.database.models import SceneImage
        from src.database.models import SessionLocal
        from src.game.round.illustration_service import RoundIllustrationService
        from src.services.image.scene_references import queued_images
        from src.services.image_storage import ImageStorageService

        db = SessionLocal()
        try:
            game = db.query(Game).filter(Game.game_id == job.game_id).first()
            if not game:
                logger.warning("[RoundIllustration] Game %s not found", job.game_id)
                return

            existing = (
                db.query(SceneImage)
                .filter(
                    SceneImage.game_id == job.game_id,
                    SceneImage.week == job.week,
                    SceneImage.round_number == job.round_number,
                    SceneImage.stage == job.stage,
                )
                .first()
            )
            existing_images = queued_images(db, job.game_id, active_only=True)

            if existing:
                saved = saved_scene_state(db, job.game_id)
                source = scene_source(saved, job.week, job.round_number)
            if existing and source.includes(existing):
                if settings.AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES:
                    from src.game.round.entity_publication import EntityOrigin

                    source.validate(job.story_text, job.stage, None, None)
                    origin = EntityOrigin.capture(
                        db, job.game_id, job.week, job.round_number, job.stage,
                        saved, source, job.expected_branch, job.character_settings,
                    )
                    snapshot_loop = SimpleNamespace(
                        player_state=SimpleNamespace(
                            character_settings=job.character_settings,
                            world_model_data=job.world_model_data,
                            established_facts=job.established_facts,
                        )
                    )
                    _ensure_entity_images_exist(
                        snapshot_loop,
                        job.game_id,
                        SimpleNamespace(event_description=job.story_text),
                        existing_images,
                        job.week,
                        job.round_number,
                        origin=origin,
                    )
                return

            illustration_service = RoundIllustrationService(
                image_client=ImageClient(),
                image_storage=ImageStorageService(),
                db_session=db,
            )
            illustration_service.generate_round_illustration(
                game_id=job.game_id,
                round_number=job.round_number,
                story_text=job.story_text,
                character_settings=job.character_settings,
                player_name=job.player_name,
                existing_images=existing_images,
                stage=job.stage,
                week=job.week,
                world_model_data=job.world_model_data,
                established_facts=job.established_facts,
                **({"expected_branch": job.expected_branch} if job.expected_branch is not None else {}),
            )
        finally:
            db.close()
    except SceneVersionConflict:
        return
    except Exception as exc:
        logger.exception("[RoundIllustration] Unexpected error: %s", exc)


def _ensure_entity_images_exist(
    game_loop, game_id: int, event, existing_images: list, week: int, round_number: int, *, origin=None
) -> None:
    """
    确保故事中涉及的所有实体（人物、物品、地点）都有图片。

    即使场景插画已存在，仍然需要检查并生成缺失的实体图片。
    这在断点续传场景特别重要：用户加载存档后，人物图片可能尚未生成。

    Args:
        game_loop: 游戏循环实例
        game_id: 游戏ID
        event: 事件对象
        existing_images: 已有的图片列表
        week: 周数
        round_number: 轮次
    """
    if not settings.AUTO_GENERATE_ENTITY_IMAGES_FOR_SCENES or origin is None:
        logger.info("[RoundIllustration] Entity image backfill for scenes is disabled")
        return

    def ensure_images():
        try:
            from src.ai.image_client import ImageClient
            from src.database.models import SessionLocal
            from src.game.round.illustration_service import RoundIllustrationService
            from src.services.image_storage import ImageStorageService

            db = SessionLocal()
            try:
                player_state = game_loop.player_state
                if not player_state:
                    return

                character_settings = player_state.character_settings or {}
                story_text = event.event_description if event else ""

                if not story_text:
                    return

                # 提取时代背景
                era = "现代"
                if character_settings.get("era"):
                    era_data = character_settings["era"]
                    if isinstance(era_data, dict):
                        era = era_data.get("era", "现代")
                    else:
                        era = str(era_data)

                # 创建服务实例
                image_client = ImageClient()
                image_storage = ImageStorageService()
                illustration_service = RoundIllustrationService(
                    image_client=image_client,
                    image_storage=image_storage,
                    db_session=db,
                )

                # 提取故事中涉及的实体
                world_model_data = player_state.world_model_data or {}
                established_facts = getattr(player_state, "established_facts", []) or []

                involved_entities = illustration_service._extract_involved_entities(
                    story_text,
                    character_settings,
                    world_model_data=world_model_data,
                    established_facts=established_facts,
                )

                # 检查每个实体是否有图片，没有则生成
                generated_count = 0
                for entity in involved_entities:
                    entity_name = entity.get("name")
                    entity_type = entity.get("type", "character")
                    entity_desc = entity.get("description", "")

                    # 检查是否已有图片
                    entity_image = illustration_service._find_entity_image(
                        existing_images, entity_name
                    )
                    if not entity_image:
                        # 没有图片，自动生成
                        logger.info(
                            f"[EntityImages] {entity_type} '{entity_name}' has no image, auto-generating..."
                        )
                        try:
                            new_image = illustration_service._generate_entity_image(
                                game_id=game_id,
                                entity_name=entity_name,
                                entity_type=entity_type,
                                description=entity_desc,
                                era=era,
                                origin=origin,
                            )
                            if new_image:
                                generated_count += 1
                                logger.info(
                                    f"[EntityImages] Auto-generated {entity_type} image for '{entity_name}': image_id={new_image.image_id}"
                                )
                            else:
                                logger.warning(
                                    f"[EntityImages] _generate_entity_image returned None for '{entity_name}'"
                                )
                        except SceneVersionConflict:
                            return
                        except (OSError, IOError) as e:
                            logger.warning(
                                f"[EntityImages] IO error generating {entity_type} image for '{entity_name}': {e}"
                            )
                        except Exception as e:
                            logger.exception(
                                f"[EntityImages] Unexpected error generating {entity_type} image for '{entity_name}': {e}"
                            )

                if generated_count > 0:
                    week_display = f"第{week + 1}周" if week is not None else "未知周"
                    logger.info(
                        f"[EntityImages] Completed: generated {generated_count} images for {week_display} round {round_number}"
                    )

            finally:
                db.close()

        except Exception as e:
            logger.exception(f"[EntityImages] Unexpected error in ensure_images: {e}")

    submit_background_job(
        f"entity-backfill:{game_id}:{week}:{round_number}",
        ensure_images,
    )


def _prefetch_options(game_loop, game_id: int, session, event) -> None:
    """
    异步预生成选项并缓存。

    在故事生成完成后（但选项未生成时）后台触发，
    这样下次加载存档时可以直接使用缓存的选项，实现零等待。

    Args:
        game_loop: 游戏循环实例
        game_id: 游戏ID
        session: GameLoopSession 实例
        event: 事件对象（包含故事描述但没有选项）
    """

    def prefetch():
        try:
            if not session or session.is_prefetching_options():
                return

            player_state = game_loop.player_state
            if not player_state:
                return

            current_week = player_state.week
            current_round = player_state.current_round

            # Check if already cached
            story_description = event.event_description if event else ""
            cached = session.get_cached_options(
                current_week, current_round, story_description
            )
            if cached:
                logger.info(
                    f"[Options Prefetch] Already cached for week={current_week}, round={current_round}"
                )
                return

            session.start_prefetching_options()
            logger.info(
                f"[Options Prefetch] Starting for game_id={game_id}, "
                f"week={current_week}, round={current_round}"
            )

            # Generate options
            story_description = event.event_description
            ai_generator = game_loop.ai_generator

            options_event = ai_generator.generate_options_only(
                story_description=story_description,
                player_state=player_state.to_prompt_context(),
                character_settings=player_state.character_settings,
                language=game_loop.language,
            )

            if options_event and options_event.options:
                # Cache the options
                session.set_cached_options(
                    current_week,
                    current_round,
                    [opt.model_dump() for opt in options_event.options],
                    story_description,
                )
                logger.info(
                    f"[Options Prefetch] Completed: cached {len(options_event.options)} options "
                    f"for game_id={game_id}"
                )
            else:
                logger.warning("[Options Prefetch] Failed: no options generated")

        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"[Options Prefetch] Data error: {e}")
        except Exception as e:
            logger.exception(f"[Options Prefetch] Unexpected error: {e}")
        finally:
            if session:
                session.finish_prefetching_options()

    submit_background_job(f"options-prefetch:{game_id}", prefetch)


def make_sse_event(event_type: str, data, event_id: Optional[int] = None) -> str:
    """Format an SSE event string with optional event ID for reconnection support."""
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    return f"{id_line}event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def clear_sse_cache_if_retry(status: dict, session) -> None:
    """Clear SSE cache when retry status is detected.

    This ensures that when a story is being regenerated due to consistency issues,
    the old cached chunks are removed so the frontend starts fresh.
    """
    if session is not None and status.get("phase") == "retry":
        logger.info("[SSE] Retry detected, clearing SSE cache for fresh start")
        session.clear_sse_cache()


def _persist_generated_event_state(
    game_loop, game_id: int, transaction: Optional[GenerationSnapshot] = None
) -> bool:
    """Report the durable result without exposing database exception messages."""
    try:
        state = game_loop.get_state()
        persisted = bool(state and (
            transaction.save(state) if transaction else get_db().save_game_progress(game_id, state)
        ))
        emit_diagnostic("story_persistence", phase="save", game_id=game_id,
                        outcome="passed" if persisted else "failed", persisted=persisted,
                        error_code=None if persisted else "PERSISTENCE_FAILED")
        return persisted
    except (EventGenerationConflict, QuotaExhausted):
        raise
    except Exception as exc:
        emit_diagnostic("story_persistence", phase="save", outcome="failed", error=exc,
                        game_id=game_id, persisted=False, error_code="PERSISTENCE_FAILED")
        return False


def _set_generation_resume_view(
    game_loop,
    game_id: int,
    phase: str,
    error: str = "",
    failure: Optional[dict[str, Any]] = None,
    transaction: Optional[GenerationSnapshot] = None,
    operation_id: Optional[str] = None,
) -> bool:
    """A delayed progress marker cannot replace a newer saved event."""
    standalone = transaction is None
    if standalone:
        try:
            game_loop, transaction = private_generation(game_loop, game_id, None)
        except EventGenerationConflict:
            return False
    player_state = getattr(game_loop, "player_state", None)
    if player_state is None:
        return False
    original_view = getattr(player_state, "resume_view", None)
    previous_view = (
        player_state.resume_view
        if isinstance(getattr(player_state, "resume_view", None), dict)
        else {}
    )
    previous_failure = previous_view.get("failure") or previous_view.get(
        "previous_failure"
    )
    if phase == "options":
        player_state.resume_view = None
    else:
        player_state.resume_view = {
            "phase": phase,
            "story_text": "",
            "round_summary": "",
            "summary_text": "",
            "error": error,
            "completed_week": int(player_state.week),
            "completed_round": int(player_state.current_round),
        }
        if (
            phase == "generating" and operation_id
            and daily_chapter_length(player_state, game_loop.language) is not None
        ):
            # A different worker can start another attempt in the same empty slot.
            player_state.resume_view["operation_id"] = operation_id
        if failure:
            player_state.resume_view["failure"] = failure
        elif phase == "generating" and previous_failure:
            player_state.resume_view["previous_failure"] = previous_failure
    try:
        if _persist_generated_event_state(game_loop, game_id, transaction):
            return True
    except EventGenerationConflict:
        if not standalone:
            raise
    player_state.resume_view = original_view
    return False


def _enqueue_accepted_daily_projection(
    game_id: int, event: Any, player_state: Any, *, replacement: bool = False
) -> None:
    """Keep projection recovery asynchronous from an already accepted story."""

    try:
        from src.services.daily_world_projection import (
            enqueue_accepted_daily_world_projection,
        )

        enqueue_accepted_daily_world_projection(
            game_id, event, player_state, replacement=replacement
        )
    except Exception:
        logger.exception(
            "accepted daily event projection handoff failed game_id=%s", game_id
        )


def _persist_choice_state(game_loop: Any, game_id: int) -> bool:
    """Only delayed day enrichment uses this hook. Weekly choices commit in the worker."""
    from src.api.services.daily_worker_save import save_daily_enrichment

    return save_daily_enrichment(game_loop, game_id)


def build_event_generation_key(game_id: int, game_loop) -> EventGenerationKey:
    """Build the stable identity for the current round event."""
    player_state = game_loop.player_state
    from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline

    if is_daily_timeline(player_state):
        timeline = normalize_daily_timeline(player_state.timeline)
        return EventGenerationKey(
            game_id=game_id,
            week=int(timeline["week_number"] - 1),
            round_number=int(timeline["day_index"]),
            stage="event",
        )
    return EventGenerationKey(
        game_id=game_id,
        week=int(player_state.week),
        round_number=int(player_state.current_round),
        stage="event",
    )


def _generation_conflict_frame() -> str:
    # A reconnect may fail before an operation exists. Give it the same
    # read-only recovery path as a revision conflict during delivery.
    return make_sse_event("error", {"error": STALE, "code": "STALE_EVENT_REVISION", "retryable": False})


class _UnverifiedChoices(EventGenerationConflict):
    """A read request cannot replace a saved day to reconstruct its menu."""


def _unverified_choices_failure(game_loop: Any) -> dict[str, Any]:
    english = game_loop.language == "en"
    return {
        "code": GenerationFailureCode.INVALID_STORY_STRUCTURE.value,
        "summary": (
            "Choices could not be verified. Return to the save list and keep this save."
            if english else "无法核对本章选项，请返回存档列表并保留当前存档。"
        ),
        "detail": (
            "The story was not rewritten. To report this, share only the error code."
            if english else "本次没有改写正文。如需反馈，提供错误代码即可，无需发送故事内容。"
        ),
        "attempts_used": 0,
        "retryable": False,
    }


def _generation_failure(
    exc: Exception, game_loop: Any, operation: EventGenerationOperation
) -> dict[str, Any]:
    quality = getattr(game_loop, "quality_level", None) or "expert"
    failure = build_generation_failure(
        exc, quality_level=getattr(quality, "value", quality),
        operation_id=operation.operation_id,
    ).to_dict()
    if isinstance(exc, QuotaExhausted):
        failure.update(code=exc.code, summary=str(exc), detail=str(exc), retryable=True)
    elif isinstance(exc, EventGenerationConflict):
        failure.update(code="STALE_EVENT_REVISION", summary=STALE, detail=STALE, retryable=False)
    elif (
        failure["code"] == GenerationFailureCode.INVALID_STORY_STRUCTURE.value
        and isinstance(operation.key, EventGenerationKey) and operation.key.restoring_daily_choices
    ):
        failure.update(_unverified_choices_failure(game_loop))
    elif isinstance(exc, CurrentStoryRetained) or (
        isinstance(exc, StoryGenerationFailure) and exc.attempts_used > 0
        and failure["code"] != GenerationFailureCode.PERSISTENCE_FAILED.value
        and isinstance(operation.key, EventGenerationKey) and operation.key.stage == "daily"
        and operation.key.resolved_mode == "replace_current"
        and operation.key.base_event_id and operation.key.base_revision > 0
    ):
        # Both subscribers recheck the saved source before showing this message.
        english = game_loop.language == "en"
        failure.update(
            retained_current=True,
            summary=(
                "A new story could not be generated. Your original chapter and choices are unchanged."
                if english else "这次未能生成新故事，已保留原章节和选项。"
            ),
            detail=(
                "Continue reading or try again later."
                if english else "可以继续阅读原章节，或稍后再试。"
            ),
        )
    return failure


def _verify_generation_key(game_loop: Any, game_id: int, key: EventGenerationKey) -> None:
    """The worker might have been waiting behind an edit or settlement."""
    if not isinstance(key, EventGenerationKey):
        return
    if getattr(game_loop, "game_id", None) != game_id:
        return
    current = build_event_generation_key(game_id, game_loop)
    if (key.week, key.round_number) != (current.week, current.round_number):
        raise EventGenerationConflict(STALE)
    event = getattr(game_loop, "current_event", None)
    if key.base_event_id and (
        event is None or (key.base_event_id, key.base_revision) != (event.event_id, event.revision)
    ):
        raise EventGenerationConflict(STALE)
    if key.resolved_mode == "generate_missing":
        from src.game.daily_generation_intent import is_complete_daily_event

        if is_complete_daily_event(event):
            raise EventGenerationConflict(STALE)


async def require_retained_story(
    game_loop: Any, game_id: int, session: Any, key: EventGenerationKey
) -> None:
    """The subscriber may resume after another request has replaced the chapter."""
    _verify_generation_key(game_loop, game_id, key)
    event = game_loop.current_event
    if event is None:
        raise EventGenerationConflict(STALE)
    # A failed replacement has no successful receipt. Check the original chapter.
    await asyncio.to_thread(require_current_event, game_loop, game_id, session, event)
    current = game_loop.current_event
    expected = key.source_digest or key.original_digest
    if current is None or (
        expected and story_source_digest(current, game_loop.player_state.save_branch) != expected
    ):
        raise EventGenerationConflict(STALE)
    try:
        require_source_event(current, game_loop.player_state.current_event_data)
    except StoryEditConflict as exc:
        raise EventGenerationConflict(STALE) from exc


def _run_event_generation_operation(operation, game_loop, game_id: int, session) -> None:
    """Publish success only after the accepted state is durably saved."""
    with delivery_scope(game_loop), diagnostic_context(
        game_id=game_id,
        user_id=getattr(session, "user_id", None),
        operation_id=operation.operation_id,
        job_type="story_generation",
        attempt_id=operation.operation_id,
    ):
        with _get_game_state_lock(game_id):
            prior_state = None
            prior_event = None
            transaction = None
            committed = False
            marker_saved = False
            try:
                _verify_generation_key(game_loop, game_id, operation.key)
                draft, transaction = private_generation(
                    game_loop, game_id, session, regeneration_receipt_id=operation.regeneration_receipt_id,
                    source_digest=operation.key.source_digest,
                    checking_publication=(
                        isinstance(operation.key, EventGenerationKey) and operation.key.restoring_daily_choices
                    ),
                )
                if isinstance(operation.key, EventGenerationKey) and (
                    operation.key.restoring_daily_choices or operation.key.resolved_mode == "weekly_choices"
                ):
                    if transaction is None:
                        raise EventGenerationConflict(STALE)
                    restored = (
                        transaction.restore_daily_choices()
                        if operation.key.restoring_daily_choices and transaction.source._loaded_weekly_slot is None
                        else transaction.restore_weekly_choices()
                    )
                    if restored is not None:
                        committed = True
                        note_existing(options_only=True)
                        operation.publish_story(restored.event_description)
                        operation.complete(restored)
                        emit_diagnostic("story_operation", phase="delivery", outcome="completed", persisted=True)
                        return
                if transaction:
                    if not _set_generation_resume_view(
                        draft, game_id, "generating", transaction=transaction,
                        operation_id=operation.operation_id,
                    ):
                        raise StoryGenerationFailure(
                            "Generation marker could not be persisted",
                            failure_code=GenerationFailureCode.PERSISTENCE_FAILED,
                        )
                    transaction.reset_draft()
                else:
                    prior_state = copy.deepcopy(getattr(game_loop, "player_state", None))
                    prior_event = copy.deepcopy(getattr(game_loop, "current_event", None))
                marker_saved = True
                emit_diagnostic("story_operation", phase="generation", outcome="started")
                chunks: list[str] = []
                event = draft.generate_round_event(
                    stream_callback=chunks.append,
                    status_callback=operation.publish_phase,
                    session=session,
                    force_regenerate=(operation.key.resolved_mode == "generate_missing"),
                    operation_id=operation.operation_id,
                )
                if event is None:
                    raise RuntimeError("No event returned from event generation")
                if not _set_generation_resume_view(
                    draft, game_id, "options", transaction=transaction
                ):
                    raise StoryGenerationFailure(
                        "Generated story could not be persisted",
                        failure_code=GenerationFailureCode.PERSISTENCE_FAILED,
                    )
                committed = True
                _enqueue_accepted_daily_projection(game_id, event, game_loop.player_state)
                for chunk in chunks:
                    operation.publish_story(chunk)
                operation.complete(event)
                emit_diagnostic("story_operation", phase="delivery", outcome="completed", persisted=True)
            except Exception as exc:
                if not committed and prior_state is not None:
                    live_state = getattr(game_loop, "player_state", None)
                    fields = getattr(type(prior_state), "model_fields", None)
                    if fields and live_state is not None:
                        for field_name in fields:
                            setattr(live_state, field_name, copy.deepcopy(getattr(prior_state, field_name)))
                    else:
                        game_loop.player_state = prior_state
                    game_loop.current_event = prior_event
                failure = _generation_failure(exc, game_loop, operation)
                length_changed = (
                    isinstance(exc, ChapterLengthChanged) and transaction is not None
                    and (transaction.source.resume_view or {}).get("phase") == "generating"
                    and (transaction.source.resume_view or {}).get("operation_id") == operation.operation_id
                )
                if length_changed:
                    # The failure write rechecks the original marker under the game lock.
                    failure.update(
                        code=GenerationFailureCode.PERSISTENCE_FAILED.value, retryable=True,
                        summary="生成期间章节篇幅已更改", detail="本章尚未保存，请按当前篇幅重新生成。",
                    )
                if marker_saved and not committed and (
                    length_changed or not isinstance(exc, EventGenerationConflict)
                ):
                    try:
                        if transaction:
                            transaction.reset_draft()
                        saved = _set_generation_resume_view(
                            draft, game_id, "failed", failure["summary"],
                            failure=failure, transaction=transaction,
                        )
                        if not saved:
                            emit_diagnostic("story_failure_persistence", phase="save_failure", outcome="failed",
                                            error_code="PERSISTENCE_FAILED", persisted=False)
                    except EventGenerationConflict as conflict:
                        # The provider failure belongs to a retired branch. No
                        # subscriber should retry it against the new chapter.
                        failure = _generation_failure(conflict, game_loop, operation)
                        emit_diagnostic("story_failure_persistence", phase="save_failure", outcome="failed",
                                        error=conflict, error_code=failure["code"], persisted=False)
                    except Exception as save_error:
                        emit_diagnostic("story_failure_persistence", phase="save_failure", outcome="failed",
                                        error=save_error, error_code="PERSISTENCE_FAILED", persisted=False)
                emit_diagnostic("story_operation", phase="delivery", outcome="failed",
                                error=exc, error_code=failure["code"], persisted=committed)
                operation.fail(failure["summary"], failure=failure)
                return
            try:
                from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch
                ensure_daily_recommended_prefetch(
                    game_id=game_id, user_id=getattr(session, "user_id", None), game_loop=game_loop,
                )
            except Exception as exc:
                emit_diagnostic("story_postprocess", phase="prefetch", outcome="failed", error=exc)
            try:
                _trigger_round_illustration_generation(game_loop, game_id, event, stage="event")
            except Exception as exc:
                emit_diagnostic("story_postprocess", phase="illustration", outcome="failed", error=exc)


def get_or_start_round_event_generation(
    game_loop,
    game_id: int,
    session,
    last_event_id: Optional[int] = None,
):
    """Return the current operation and start its worker exactly once."""
    from src.game.daily_timeline import is_daily_timeline

    if is_daily_timeline(game_loop.player_state):
        return _get_or_start_daily_operation(
            game_loop,
            game_id,
            session,
            "ensure_current",
            last_event_id,
        )
    from src.game.weekly_choices import weekly_choices_pending

    key = build_event_generation_key(game_id, game_loop)
    if weekly_choices_pending(game_loop.player_state):
        event = game_loop.current_event
        if event is None or event.options:
            raise EventGenerationConflict(STALE)
        key = replace(
            key, resolved_mode="weekly_choices", base_event_id=event.event_id,
            base_revision=event.revision, source_digest=story_source_digest(event, game_loop.player_state.save_branch),
        )
    operation, should_start = session.event_generation.get_or_create(key)
    if should_start:
        _get_sse_thread_pool().submit(
            bind_current_context(
                _run_event_generation_operation,
                operation,
                game_loop,
                game_id,
                session,
            )
        )
    return operation, should_start


async def wait_for_event_generation(operation, timeout: float = SSE_STREAM_TIMEOUT):
    """Wait for a terminal snapshot without cancelling the background job."""
    deadline = asyncio.get_running_loop().time() + timeout
    while operation.status == "running":
        if asyncio.get_running_loop().time() >= deadline:
            raise asyncio.TimeoutError
        await asyncio.sleep(0.1)
    return operation.snapshot_after(-1)


async def wait_for_demanded_daily_prefetch(
    game_loop, game_id: int, timeout: float = SSE_STREAM_TIMEOUT
) -> Optional[Any]:
    """Join a selected speculative job before starting canonical generation."""

    from config.feature_flags import get_feature

    if not get_feature("daily_recommended_prefetch"):
        return None
    from src.services.daily_recommended_prefetch import probe_demanded_prefetch

    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        probe = probe_demanded_prefetch(game_id=game_id, game_loop=game_loop)
        if probe.event is not None:
            return probe.event
        if not probe.pending:
            return None
        if asyncio.get_running_loop().time() >= deadline:
            raise asyncio.TimeoutError
        await asyncio.sleep(0.1)


async def stream_round_event(
    game_loop, game_id: int, session=None, last_event_id: Optional[int] = None
):
    """Subscribe to one durable round-event generation operation."""
    if session is None:
        from src.api.session_store import GameLoopSession

        session = GameLoopSession(game_loop=game_loop, game_id=game_id)

    wait = SubscriberWait(game_loop, "sse")
    try:
        prefetched_event = await wait_for_demanded_daily_prefetch(game_loop, game_id)
    except asyncio.TimeoutError:
        wait.finish("prefetch", "timeout")
        yield make_sse_event(
            "error",
            {
                "error": "Recommended next-day generation is still running; reconnect to continue waiting"
            },
        )
        return
    if prefetched_event is not None:
        yield make_sse_event("status", {"phase": "prefetch_hit"})
        async for frame in return_existing_event(
            prefetched_event, game_loop=game_loop, game_id=game_id, session=session,
            wait=wait, source="prefetch",
        ):
            yield frame
        return

    try:
        operation, should_start = get_or_start_round_event_generation(
            game_loop, game_id, session, last_event_id
        )
    except EventGenerationConflict as exc:
        wait.finish("unresolved", "failed")
        payload: dict[str, Any] = {"error": str(exc)}
        if isinstance(exc, _UnverifiedChoices):
            payload.update(_unverified_choices_failure(game_loop))
        yield make_sse_event("error", payload)
        return

    source = operation_source(operation, should_start)
    initial_status = {"phase": "preparing" if should_start else "resuming"}
    if should_start and operation.key.stage == "daily":
        initial_status.update(
            operation_id=operation.operation_id, requested_intent="ensure_current",
            resolved_mode=operation.key.resolved_mode,
        )
    yield make_sse_event("status", initial_status)
    async for frame in _stream_saved_operation(
        operation, game_loop, game_id, session, last_event_id, wait=wait, source=source
    ):
        yield frame


async def _stream_saved_operation(
    operation: EventGenerationOperation, game_loop: Any, game_id: int, session: Any,
    last_event_id: Optional[int], *, wait: SubscriberWait, source: str,
    source_branch: Optional[str] = None,
) -> AsyncIterator[str]:
    """A subscriber can pause between receiving the story and the final choices."""
    async def check_delivery(result: Any) -> None:
        async with story_delivery(session, game_loop, source_branch):
            if result is not None:
                await asyncio.to_thread(
                    require_current_event, game_loop, game_id, session, result,
                    regeneration_digest=operation.key.regeneration_digest,
                )

    cursor = -1 if last_event_id is None else last_event_id
    last_phase_payload: Optional[dict[str, Any]] = None
    last_retry_version = 0
    last_heartbeat = asyncio.get_running_loop().time()
    while True:
        snapshot = operation.snapshot_after(cursor)
        if snapshot.replayed:
            source = "replayed"
        if snapshot.retry_version > last_retry_version:
            last_retry_version = snapshot.retry_version
            last_phase_payload = snapshot.retry_payload
            if cursor < snapshot.retry_start_event_id:
                yield make_sse_event("status", snapshot.retry_payload)
        if snapshot.phase_payload != last_phase_payload:
            last_phase_payload = snapshot.phase_payload
            yield make_sse_event("status", snapshot.phase_payload)
        try:
            if snapshot.status == "completed":
                if snapshot.result is None:
                    wait.finish(source, "failed")
                    yield make_sse_event("error", {"error": "Event generation returned no result"})
                    return
                for event_id, chunk in snapshot.chunks:
                    await check_delivery(snapshot.result)
                    yield make_sse_event("story", chunk, event_id=event_id)
                await check_delivery(snapshot.result)
                wait.finish(source)
                yield make_sse_event("complete", snapshot.result.model_dump())
                return
            if snapshot.status == "failed":
                async with story_delivery(session, game_loop, source_branch):
                    if snapshot.failure and snapshot.failure.get("retained_current"):
                        await require_retained_story(game_loop, game_id, session, operation.key)
                wait.finish(source, "failed")
                payload = {"error": snapshot.error or "Event generation failed"}
                if snapshot.failure:
                    payload.update(snapshot.failure)
                yield make_sse_event("error", payload)
                return
        except EventGenerationConflict:
            wait.finish(source, "failed")
            await asyncio.to_thread(discard_rewound_session, session, game_loop)
            yield _generation_conflict_frame()
            return
        except StoryDeliveryUnavailable as exc:
            wait.finish(source, "failed")
            yield make_sse_event("error", {"error": exc.detail, "status": exc.status_code, "retryable": True})
            return

        now = asyncio.get_running_loop().time()
        if now - last_heartbeat >= HEARTBEAT_INTERVAL:
            last_heartbeat = now
            # A restart is an edge, not a phase that a keepalive may replay.
            # Older clients act on "retry" even when the heartbeat flag is set.
            phase = "processing" if snapshot.phase == "retry" else snapshot.phase
            yield make_sse_event("status", {"phase": phase, "heartbeat": True})
        await asyncio.sleep(0.1)


def _daily_choice_snapshot(
    game_loop: Any, game_id: int, event: Any, event_id: Optional[str],
) -> tuple[int, Any]:
    from src.database.models import GameState, SessionLocal
    from src.database.state_repository import gameplay_snapshot
    from src.game.round.daily_choice_processor import matches_daily_source
    from src.game.state import PlayerState

    with SessionLocal() as session:
        latest = (
            session.query(GameState.state_id, GameState.state_json)
            .filter(GameState.game_id == game_id)
            .order_by(GameState.state_id.desc())
            .first()
        )
        if latest is None or not isinstance(latest.state_json, dict) or game_loop.game_id != game_id:
            raise ValueError("stale_event_revision")
        saved = gameplay_snapshot(session, game_id, latest.state_json)
    # Never let a queued worker adopt a new branch from an identical saved chapter.
    if saved.get("save_branch") != game_loop.player_state.save_branch:
        raise ValueError("stale_event_revision")
    live = game_loop.player_state
    source = PlayerState.from_dict(saved)
    from src.game.weekly_choices import weekly_slot_blocked

    if weekly_slot_blocked(live) or weekly_slot_blocked(source):
        raise ValueError("stale_event_revision")
    if not is_daily_timeline(saved):
        from src.api.services.generation_snapshot import _same_chapter
        from src.game.pending_weekly_scene import pending_weekly_scene

        # First load can show a complete weekly menu on the calendar without
        # writing it. Rebuild that exact pending chapter from the selected
        # source ID. Never synthesize a receipt or pre-save the migration.
        projected = source.to_dict()
        marker = pending_weekly_scene(projected)
        if (
            event is None or saved.get("day_history") or marker is None
            or not marker.loaded_from(live, saved) or not _same_chapter(live, source)
        ):
            raise ValueError("stale_event_revision")
        saved = projected

    day = live.timeline["day_index"]
    if event is None or not matches_daily_source(saved, event, day):
        # Reconnects and mismatched sources may only replay a durable receipt.
        # The processor checks its revision and option index before returning it.
        if not any(record.get("event_id") == event_id for record in saved.get("day_history") or []):
            raise ValueError("stale_event_revision")
    return int(latest.state_id), source


class _PrefetchLengthChanged(StaleGameState):
    """The locked game now asks for a different length than the staged next day."""


class _DailyChoiceNotCommitted(StaleGameState):
    """Only the guarded prefetch handoff can prove this settlement rolled back."""

    def __init__(self, digest: str):
        super().__init__("stale_event_prefetch")
        self.source_digest = digest


def _settle_daily_choice(
    game_loop: Any, game_id: int, *, event_id: Optional[str], revision: Optional[int],
    option_index: int, session: Any = None, reconnect: bool = False,
    source_digest: Optional[str] = None,
    sleep_mode: bool = False,
) -> Dict[str, Any]:
    """Use the same choice commit boundary for synchronous and SSE requests."""
    from src.api.services.choice_source import require_choice_receipt, require_choice_source
    from src.api.services.generation_snapshot import _matches_event, _same_chapter, _saved_state
    from config.feature_flags import get_feature
    from src.database.game_repository import current_chapter_length
    from src.services.daily_recommended_prefetch import (
        consume_ready_prefetch,
        finalize_choice_prefetch,
        resolve_choice_prefetch_for_game,
    )

    persisted = False
    retrying = False

    def require_owner() -> None:
        if session is not None and (
            session.retired or session.preview or session.game_id != game_id or session.game_loop is not game_loop
        ):
            raise StaleGameState("stale_event_revision")
        if retrying and (
            game_loop.game_id != game_id or game_loop.player_state is not live
            or game_loop.current_event is not event or not _same_chapter(source, live)
            or not _matches_event(game_loop)
        ):
            raise StaleGameState("stale_event_revision")

    def guard(db: Any) -> bool:
        require_owner()
        game = db.get(Game, game_id)
        if game is not None and not ends_story(source) and not can_generate(db, game.user_id):
            raise QuotaExhausted()
        if sleep_mode:
            from src.services.story_sleep import sleep_mode_available

            if not sleep_mode_available(db, session.user_id):
                raise StaleGameState("sleep_mode_unavailable")
        if retrying and not _same_chapter(source, _saved_state(db, game_id)):
            raise StaleGameState("stale_event_revision")
        if resolution is not None and resolution.next_event is not None:
            if event is None:
                return False
            if not consume_ready_prefetch(db, resolution):
                if resolution.listen != (current_chapter_length(db, game_id) == "listen"):
                    raise _PrefetchLengthChanged("stale_event_prefetch")
                raise _DailyChoiceNotCommitted(story_source_digest(event, source.save_branch))
        return True

    def persist(candidate: Any) -> bool:
        nonlocal persisted
        if not settling:
            raise ValueError("stale_event_revision")
        if source_digest is not None:
            candidate.day_history[-1]["choice_source_digest"] = source_digest
        persisted = get_db().save_game_progress(
            game_id, candidate, expected_state_id=source_id, snapshot_guard=guard,
            commit_guard=story_commit_owner(game_loop, session, game_id),
        )
        return persisted

    def settle() -> Dict[str, Any]:
        result: Dict[str, Any] = game_loop.make_round_choice(
            option_index=option_index, event_id=event_id, revision=revision,
            persist_callback=persist, prefetched_event=resolution.next_event if resolution else None,
            settlement_source=source,
        )
        return result

    # Rewrites and late workers also use the loop's re-entrant settlement lock.
    # Keep the candidate tied to the exact version validated by make_round_choice.
    with getattr(game_loop, "_daily_mutation_lock", None) or RLock():
        require_owner()
        resolution = None
        live = game_loop.player_state
        event = getattr(game_loop, "current_event", None)
        settling = (
            not reconnect and event is not None and (event.event_id, event.revision) == (event_id, revision)
        )
        source_id, source = _daily_choice_snapshot(game_loop, game_id, event if settling else None, event_id)
        prior = next((row for row in reversed(source.day_history) if row.get("event_id") == event_id), None)
        if prior is not None:
            require_choice_receipt(game_id, prior, source.save_branch, source_digest, daily=True)
        elif settling and event is not None:
            require_choice_source(game_id, event, source.save_branch, source_digest)
        # Check the same locked, versioned menu as a manual settlement.
        # A reconnect can only read its existing receipt, never submit again.
        if sleep_mode and settling:
            if not source_digest or [
                index for index, option in enumerate(event.options) if option.likely_choice
            ] != [option_index]:
                raise ValueError("stale_event_revision")
        require_owner()
        if settling:
            game_loop._daily_postprocess_persist_callback = lambda: _persist_choice_state(game_loop, game_id)
        if settling and get_feature("daily_recommended_prefetch"):
            try:
                resolution = resolve_choice_prefetch_for_game(
                    game_id=game_id, game_loop=game_loop, option_index=option_index,
                )
            except Exception:
                logger.exception("Recommended prefetch unavailable during daily choice")
        try:
            result = settle()
        except _PrefetchLengthChanged:
            # The guard rejected the staged copy before any write or publication.
            # Retry once without prose, pinned to the original source and owner.
            if persisted or resolution is None:
                raise
            retrying = True
            require_owner()
            resolution = replace(resolution, next_event=None, invalid_reason="source_mismatch")
            result = settle()
        # A duplicate returns the historical result without calling persist.
        # A ready recommendation becomes the next chapter in this commit.
        # It bypasses both normal generation and the late prefetch worker.
        if persisted and result.get("prefetch_hit") and get_feature("daily_world_projection_v1"):
            _enqueue_accepted_daily_projection(game_id, game_loop.current_event, live)
        if persisted and resolution is not None and resolution.next_event is None:
            try:
                finalize_choice_prefetch(resolution)
            except Exception:
                logger.exception("Recommended prefetch bookkeeping failed after daily choice")
        return result


async def stream_choice(
    game_loop,
    option_index: int,
    game_id: int,
    session=None,
    last_event_id: Optional[int] = None,
    is_custom: bool = False,
    custom_text: str = "",
    event_id: Optional[str] = None,
    revision: Optional[int] = None,
    weekly_request: Optional[WeeklyChoice] = None,
    source_digest: Optional[str] = None,
    source_branch: Optional[str] = None,
    sleep_mode: bool = False,
):
    """Stream progress while the worker runs, then deliver only a verified saved choice."""
    from src.api.session_store import GameLoopSession

    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    daily_mode = is_daily_timeline(getattr(game_loop, "player_state", None))
    if session is None:
        session = GameLoopSession(game_loop, game_id)
    if not daily_mode and weekly_request is None:
        weekly_request = WeeklyChoice(
            copy.deepcopy(game_loop.current_event),
            option_index=None if is_custom else option_index,
            custom_text=custom_text if is_custom else None,
            event_id=event_id, revision=revision, reconnect=last_event_id is not None,
            source_digest=source_digest,
        )
    wait = SubscriberWait(game_loop, "sse", weekly_request.entry) if weekly_request else None
    closed = [False]

    def status_cb(status):
        if closed[0] or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(q.put_nowait, ("status", {"phase": status}))
        except RuntimeError:
            closed[0] = True

    result_holder: List[Optional[Dict[str, Any]]] = [None]
    error_holder: List[Optional[Exception]] = [None]

    def _run_locked():
        try:
            if weekly_request is not None and wait is not None:
                result_holder[0] = settle_weekly_choice(
                    game_loop, game_id, session, weekly_request, status_cb, wait=wait
                )
            elif is_custom:
                raise ValueError("custom_choice_disabled")
            else:
                result_holder[0] = _settle_daily_choice(
                    game_loop, game_id, event_id=event_id, revision=revision, option_index=option_index,
                    session=session, reconnect=last_event_id is not None, source_digest=source_digest,
                    sleep_mode=sleep_mode,
                )
        except (SQLAlchemyError, StoryDeliveryUnavailable) as e:
            # The first menu read may fail even if the final branch read
            # succeeds. Carry the exception to the same public handler.
            error_holder[0] = e
        except (ValueError, TypeError, KeyError, EventGenerationConflict) as e:
            if isinstance(e, EventGenerationConflict) or e.args == ("stale_event_revision",):
                error_holder[0] = EventGenerationConflict(str(e))
            else:
                if source_branch is None:
                    discard_rewound_session(session, game_loop)
                logger.warning("[stream_choice] Data error in run type=%s", type(e).__name__)
                error_holder[0] = e
        except Exception as e:
            logger.exception(f"[stream_choice] Unexpected error in run(): {e}")
            error_holder[0] = e
        finally:
            if not closed[0] and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(q.put_nowait, ("__done__", None))
                except RuntimeError:
                    pass

    def run():
        # P0-并发修复：与同 game 的事件生成/重生成/改写串行化，
        # 防止多个 worker 同时改写 player_state/current_event。
        with _get_game_state_lock(game_id):
            _run_locked()

    # Immediately tell the client we're alive and processing
    yield make_sse_event("status", {"phase": "preparing"})

    _get_sse_thread_pool().submit(bind_current_context(run))

    # Heartbeat + timeout: use module-level constants
    last_event_time = asyncio.get_event_loop().time()

    timed_out = False
    while True:
        try:
            event_type, data = await asyncio.wait_for(
                q.get(), timeout=HEARTBEAT_INTERVAL
            )
            last_event_time = asyncio.get_event_loop().time()
        except asyncio.TimeoutError:
            # Check if overall timeout exceeded
            elapsed = asyncio.get_event_loop().time() - last_event_time
            if elapsed > SSE_STREAM_TIMEOUT:
                closed[0] = True
                timed_out = True
                error_holder[0] = TimeoutError("Timeout processing choice")
                break
            # Send heartbeat to keep connection alive
            yield make_sse_event("status", {"phase": "processing", "heartbeat": True})
            continue

        if event_type == "__done__":
            break

        yield make_sse_event(event_type, data)

    result = result_holder[0]
    try:
        async with story_delivery(session, game_loop, source_branch):
            if error_holder[0] is None and result is not None and weekly_request is not None:
                saved = await asyncio.to_thread(
                    saved_weekly_result, game_loop, game_id, session, weekly_request
                )
                if saved != result:
                    raise EventGenerationConflict(STALE)

        error = error_holder[0]
        if isinstance(error, (SQLAlchemyError, StoryDeliveryUnavailable, EventGenerationConflict)):
            raise error
        if error is not None:
            if wait is not None:
                wait.finish(outcome="timeout" if timed_out else "failed")
            failure: Dict[str, Any] = {"error": str(error)}
            if isinstance(error, QuotaExhausted):
                failure.update(code=error.code, retryable=False)
            if not timed_out and isinstance(error, _DailyChoiceNotCommitted):
                failure.update(
                    code="DAILY_CHOICE_NOT_COMMITTED", source_digest=error.source_digest,
                    option_index=option_index, retryable=False,
                )
            yield make_sse_event("error", failure)
            return
        if result is None:
            if wait is not None:
                wait.finish(outcome="failed")
            yield make_sse_event("error", {"error": "No result from choice processing"})
            return
        if (
            weekly_request is not None and (last_event_id is None or last_event_id < 0)
            and result.get("story_continuation")
        ):
            yield make_sse_event("story", result["story_continuation"], event_id=0)
            async with story_delivery(session, game_loop, source_branch):
                if result != await asyncio.to_thread(
                    saved_weekly_result, game_loop, game_id, session, weekly_request
                ):
                    raise EventGenerationConflict(STALE)
    except EventGenerationConflict as exc:
        if source_branch is None:
            await asyncio.to_thread(discard_rewound_session, session, game_loop)
        if wait is not None:
            wait.finish(outcome="failed")
        yield make_sse_event("error", {"error": str(exc), "code": "STALE_EVENT_REVISION", "status": 409})
        return
    except (SQLAlchemyError, StoryDeliveryUnavailable) as exc:
        if wait is not None:
            wait.finish(outcome="failed")
        # A receipt may already be committed. Keep its owner for a safe retry.
        logger.warning("Choice delivery check unavailable error_type=%s", type(exc).__name__)
        yield make_sse_event("error", {
            "error": "Unable to verify the saved choice. Please retry.",
            "status": 503,
            "retryable": True,
        })
        return
    if wait is not None:
        wait.finish()
    yield make_sse_event("complete", result)


async def return_sse_error(message: str):
    """Return error as SSE stream."""
    yield make_sse_event("error", {"error": message, "message": message})


async def return_existing_event(
    event: Any, *, game_loop: Any = None, game_id: int = 0, session: Any = None,
    wait: Optional[SubscriberWait] = None, source: str = "existing",
) -> AsyncIterator[str]:
    """The response can be subscribed after the saved version changed."""
    try:
        await asyncio.to_thread(require_current_event, game_loop, game_id, session, event)
    except EventGenerationConflict:
        if wait is not None:
            wait.finish(source, "failed")
        yield _generation_conflict_frame()
        return
    if wait is not None:
        wait.finish(source)
    yield make_sse_event("complete", event.model_dump())


async def replay_cached_then_complete(
    session: Any, last_event_id: int, event: Any, *, game_loop: Any = None, game_id: int = 0,
    wait: Optional[SubscriberWait] = None,
) -> AsyncIterator[str]:
    """Send complete event for reconnection after generation finished.

    Frontend already has the story content, just send the complete event.
    """
    logger.info(
        f"Reconnection after completion, sending complete event directly (last_event_id={last_event_id})"
    )
    yield make_sse_event("status", {"phase": "resuming"})
    async for frame in return_existing_event(
        event, game_loop=game_loop, game_id=game_id, session=session, wait=wait, source="replayed"
    ):
        yield frame


def _build_daily_operation_key(
    game_id: int,
    game_loop,
    resolution,
) -> EventGenerationKey:
    from src.game.daily_timeline import normalize_daily_timeline

    timeline = normalize_daily_timeline(game_loop.player_state.timeline)
    return EventGenerationKey(
        game_id=game_id,
        week=int(timeline["week_number"] - 1),
        round_number=int(timeline["day_index"]),
        stage="daily",
        resolved_mode=resolution.resolved_mode,
        base_event_id=resolution.base_event_id,
        base_revision=resolution.base_revision,
    )


def _run_daily_regeneration_operation(operation, game_loop, game_id: int, session) -> None:
    with delivery_scope(game_loop, "regeneration"), diagnostic_context(
        game_id=game_id,
        user_id=getattr(session, "user_id", None),
        operation_id=operation.operation_id,
        job_type="story_regeneration",
        attempt_id=operation.operation_id,
    ):
        _run_daily_regeneration_operation_impl(operation, game_loop, game_id, session)


def _run_daily_regeneration_operation_impl(
    operation, game_loop, game_id: int, session
) -> None:
    """Keep the prior complete event playable if replacement fails."""
    try:
        if operation.key.stage == "weekly":
            event = regenerate_weekly_event(
                game_loop, game_id, session, status_callback=operation.publish_phase,
                key=operation.key, regeneration_receipt_id=operation.regeneration_receipt_id,
            )
            operation.publish_story(event.event_description)
            operation.complete(event)
            emit_diagnostic("story_operation", phase="delivery", outcome="completed", persisted=True)
            return

        from src.game.daily_event_revision import regenerate_daily_event_atomically
        with _get_game_state_lock(game_id):
            _verify_generation_key(game_loop, game_id, operation.key)
            draft, transaction = private_generation(
                game_loop, game_id, session, regeneration_receipt_id=operation.regeneration_receipt_id,
                source_digest=operation.key.source_digest or operation.key.original_digest,
            )
            event = regenerate_daily_event_atomically(
                draft,
                operation_id=operation.operation_id,
                persist_callback=transaction.save if transaction else (
                    lambda candidate: get_db().save_game_progress(game_id, candidate)
                ),
                status_callback=operation.publish_phase,
                session=session,
            )
            _clear_replaced_cache(session)
            operation.publish_story(event.event_description)
            operation.complete(event)
            emit_diagnostic("story_operation", phase="delivery", outcome="completed", persisted=True)
            _after_daily_edit(game_id, game_loop, event, session)
    except Exception as exc:
        # The provider can fail before a late save discovers an intervening rewind.
        discard_rewound_session(session, game_loop)
        emit_diagnostic("story_operation", phase="replacement", outcome="failed", error=exc)
        failure = _generation_failure(exc, game_loop, operation)
        operation.fail(failure["summary"], failure=failure)


def _run_daily_operation(
    operation: EventGenerationOperation, game_loop: Any, game_id: int, session: Any,
    *, replay_only: bool = False,
) -> None:
    """Dispatch replacement or recover its committed result without another provider call."""
    digest = operation.key.regeneration_digest
    try:
        if digest:
            if not replay_only:
                def require_owner() -> None:
                    if (
                        session.retired or session.preview or session.game_id != game_id
                        or session.game_loop is not game_loop
                    ):
                        raise StaleGameState("stale_regeneration")

                require_owner()
                operation.regeneration_receipt_id = reserve_or_replay(
                    game_id, session.user_id, digest, expected_branch=game_loop.player_state.save_branch,
                    require_owner=require_owner,
                )
            if operation.regeneration_receipt_id is None:
                operation.mark_receipt_replay()
                event = game_loop.current_event
                require_current_event(
                    game_loop, game_id, session, event, regeneration_digest=digest
                )
                operation.publish_story(event.event_description)
                operation.complete(event)
                return
            with keep_reservation(operation.regeneration_receipt_id):
                _dispatch_daily_operation(operation, game_loop, game_id, session)
        else:
            _dispatch_daily_operation(operation, game_loop, game_id, session)
    except Exception as exc:
        if isinstance(exc, StaleGameState):
            exc = EventGenerationConflict(STALE)
        if isinstance(exc, EventGenerationConflict):
            discard_rewound_session(session, game_loop)
        failure = _generation_failure(exc, game_loop, operation)
        operation.fail(failure["summary"], failure=failure)
    finally:
        if operation.regeneration_receipt_id is not None and operation.status != "completed":
            try:
                fail_receipt(operation.regeneration_receipt_id)
            except Exception as exc:
                logger.warning("Could not close failed regeneration error_type=%s", type(exc).__name__)


def _dispatch_daily_operation(
    operation: EventGenerationOperation, game_loop: Any, game_id: int, session: Any
) -> None:
    operation.publish_phase(
        {
            "phase": (
                "regenerating"
                if operation.key.resolved_mode == "replace_current"
                else "generating"
            ),
            "operation_id": operation.operation_id,
            "resolved_mode": operation.key.resolved_mode,
        }
    )
    if operation.key.resolved_mode == "replace_current":
        _run_daily_regeneration_operation(operation, game_loop, game_id, session)
    else:
        _run_event_generation_operation(operation, game_loop, game_id, session)


def _daily_slot_matches(operation, key: EventGenerationKey) -> bool:
    return (
        operation.key.game_id,
        operation.key.week,
        operation.key.round_number,
    ) == (key.game_id, key.week, key.round_number)


def _get_or_start_daily_operation(
    game_loop: Any, game_id: int, session: Any, requested_intent: Any,
    last_event_id: Optional[int], *, regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
) -> tuple[EventGenerationOperation, bool]:
    """Resolve and coalesce every daily ensure/replacement request."""

    from src.game.daily_generation_intent import (
        pending_daily_choices, read_daily_story, resolve_daily_generation_intent, versioned_daily_story,
    )

    from src.game.weekly_choices import weekly_slot_blocked

    if weekly_slot_blocked(game_loop.player_state, checking_publication=requested_intent == "ensure_current"):
        raise EventGenerationConflict(STALE)
    current_event = getattr(game_loop, "current_event", None)
    resolution = resolve_daily_generation_intent(requested_intent, current_event)
    key = _build_daily_operation_key(game_id, game_loop, resolution)
    if requested_intent == "ensure_current" and resolution.resolved_mode == "generate_missing":
        state = game_loop.player_state
        pending = pending_daily_choices(state)
        if pending is None and getattr(state, "_loaded_weekly_slot", None):
            from src.game.weekly_choices import weekly_source

            projection = weekly_source(state)
            if projection == current_event:
                pending = projection
            elif current_event is not None and (state.resume_view or {}).get("phase") == "generating":
                # When no menu can be proved the producer writes its ordinary
                # generation marker. Let only its exact original source rejoin.
                active = session.event_generation.current()
                if active is not None and active.status == "running" and active.key == replace(
                    key, base_event_id=current_event.event_id, base_revision=current_event.revision,
                    source_digest=story_source_digest(current_event, state.save_branch),
                ):
                    pending = current_event
        if pending is not None:
            if pending != current_event:
                raise EventGenerationConflict(STALE)
            key = replace(key, base_event_id=pending.event_id, base_revision=pending.revision)
            source_digest = story_source_digest(pending, state.save_branch)
        elif versioned_daily_story(state) is not None:
            raise _UnverifiedChoices(_unverified_choices_failure(game_loop)["summary"])
    elif requested_intent == "replace_current" and resolution.resolved_mode == "generate_missing":
        # Explicit replacement must not write a generating marker over published prose.
        state = game_loop.player_state
        saved = versioned_daily_story(state)
        if saved is not None:
            chapter = read_daily_story(saved)
            if (
                state.resume_view is not None or chapter is None or current_event is None
                or current_event.model_dump() != chapter.model_dump()
            ):
                raise StaleRegeneration(STALE)
            key = replace(
                key, resolved_mode="replace_current",
                base_event_id=chapter.event_id, base_revision=chapter.revision,
            )
    return _join_or_start_operation(
        game_loop, game_id, session, key, requested_intent, current_event, last_event_id,
        regeneration_digest=regeneration_digest, source_digest=source_digest,
    )


def _join_or_start_operation(
    game_loop: Any, game_id: int, session: Any, key: EventGenerationKey,
    requested_intent: str, current_event: Any, last_event_id: Optional[int],
    *, regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
) -> tuple[EventGenerationOperation, bool]:
    if (
        not source_digest and key.stage == "daily" and key.resolved_mode == "replace_current"
        and isinstance(current_event, GameEvent)
    ):
        from src.game.story_edit import story_source_digest

        branch = getattr(game_loop.player_state, "save_branch", None)
        key = replace(key, original_digest=story_source_digest(current_event, branch))
    # Joining a stream must not block the event loop behind the provider call.
    current = session.event_generation.current()
    if regeneration_digest or source_digest:
        key = replace(key, regeneration_digest=regeneration_digest, source_digest=source_digest)
    if requested_intent == "replace_current" and regeneration_replay_only(game_loop, source_digest):
        # Do not evict the active operation or subscribe to work that has not
        # committed. A cursor with the original digest can still identify that operation.
        if regeneration_digest:
            replay = EventGenerationOperation(key)
            _get_sse_thread_pool().submit(
                bind_current_context(
                    _run_daily_operation, replay, game_loop, game_id, session, replay_only=True,
                )
            )
            return replay, False
        if not source_digest or last_event_id is None:
            raise StaleRegeneration(STALE)
    if not regeneration_digest and last_event_id is not None:
        if (
            current is not None and _daily_slot_matches(current, key) and current.key.stage == key.stage
            and (not source_digest or current.key.source_digest == source_digest)
        ):
            if current.key.restoring_daily_choices != key.restoring_daily_choices:
                raise StaleRegeneration(STALE)
            # Recheck the committed version at delivery, including after a subscriber pause.
            return current, False
        if requested_intent == "replace_current":
            if current is not None and current.status == "running":
                raise EventGenerationConflict("generation already running for another round")
            raise StaleRegeneration(STALE)

    operation, should_start = session.event_generation.get_or_create_for_slot(
        key, restart_completed=(key.resolved_mode == "replace_current" or bool(regeneration_digest)),
    )
    if should_start:
        if key.resolved_mode == "return_existing":
            operation.complete(current_event)
        else:
            _get_sse_thread_pool().submit(
                bind_current_context(
                    _run_daily_operation, operation, game_loop, game_id, session,
                    replay_only=last_event_id is not None,
                )
            )
    return operation, should_start


def get_or_start_regeneration(
    game_loop: Any, game_id: int, session: Any, last_event_id: Optional[int] = None,
    *, regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
) -> tuple[EventGenerationOperation, bool]:
    """Synchronous, streaming and reconnect requests share one producer per slot."""
    if is_daily_timeline(game_loop.player_state):
        return _get_or_start_daily_regeneration(
            game_loop, game_id, session, last_event_id,
            regeneration_digest=regeneration_digest, source_digest=source_digest,
        )
    from src.game.weekly_choices import weekly_slot_blocked

    if weekly_slot_blocked(game_loop.player_state):
        raise EventGenerationConflict(STALE)
    current = game_loop.current_event
    key = EventGenerationKey(
        game_id=game_id, week=int(game_loop.player_state.week),
        round_number=int(game_loop.player_state.current_round),
        stage="weekly", resolved_mode="replace_current",
        base_event_id=current.event_id if current else "",
        base_revision=current.revision if current else 0,
    )
    return _join_or_start_operation(
        game_loop, game_id, session, key, "replace_current", current, last_event_id,
        regeneration_digest=regeneration_digest, source_digest=source_digest,
    )


def _get_or_start_daily_regeneration(
    game_loop: Any, game_id: int, session: Any, last_event_id: Optional[int],
    *, regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
) -> tuple[EventGenerationOperation, bool]:
    """Compatibility wrapper for the daily replacement subscriber."""

    return _get_or_start_daily_operation(
        game_loop,
        game_id,
        session,
        "replace_current",
        last_event_id,
        regeneration_digest=regeneration_digest, source_digest=source_digest,
    )


async def _stream_daily_regeneration_operation(
    game_loop,
    game_id: int,
    session,
    *,
    last_event_id: Optional[int],
    regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
):
    """Subscribe or reconnect to one durable daily replacement transaction."""
    branch = getattr(game_loop.player_state, "save_branch", None) or "original"
    wait = SubscriberWait(game_loop, "sse", "regeneration")
    try:
        operation, should_start = get_or_start_regeneration(
            game_loop, game_id, session, last_event_id,
            regeneration_digest=regeneration_digest, source_digest=source_digest,
        )
    except StaleRegeneration:
        await asyncio.to_thread(discard_rewound_session, session, game_loop)
        wait.finish("unresolved", "failed")
        yield _generation_conflict_frame()
        return
    except EventGenerationConflict as exc:
        wait.finish("unresolved", "failed")
        yield make_sse_event("error", {"error": str(exc)})
        return

    if last_event_id is not None:
        should_start = False
    source = operation_source(operation, should_start)
    phase = "resuming"
    if should_start:
        phase = "regenerating" if operation.key.resolved_mode == "replace_current" else "generating"
    initial_status = {"phase": phase}
    if should_start:
        initial_status.update(
            operation_id=operation.operation_id, requested_intent="replace_current",
            resolved_mode=operation.key.resolved_mode,
        )
    yield make_sse_event("status", initial_status)
    async for frame in _stream_saved_operation(
        operation, game_loop, game_id, session, last_event_id, wait=wait, source=source, source_branch=branch,
    ):
        yield frame


def regenerate_weekly_event(
    game_loop: Any,
    game_id: int,
    session: Any,
    *,
    status_callback: Optional[Callable[[Any], None]] = None,
    key: Optional[EventGenerationKey] = None,
    regeneration_receipt_id: Optional[int] = None,
) -> Any:
    """Run the synchronous and streaming legacy routes under the same save boundary."""
    with _get_game_state_lock(game_id):
        if key:
            _verify_generation_key(game_loop, game_id, key)
        game_loop, transaction = private_generation(
            game_loop, game_id, session, regeneration_receipt_id=regeneration_receipt_id,
            source_digest=key.source_digest if key else None,
        )
        state = game_loop.player_state
        before = copy.deepcopy(state)
        previous_event = copy.deepcopy(game_loop.current_event)
        try:
            game_loop.current_event = None
            state.last_round_full_story = ""
            state.current_event_data = None
            from src.game.weekly_records import weekly_replacement_history

            # Bypass the old options cache. Hold streamed text until the
            # draft is committed and its source history has been restored.
            with weekly_replacement_history(state):
                event = game_loop.generate_round_event(
                    stream_callback=(lambda _chunk: None) if status_callback is not None else None,
                    status_callback=status_callback,
                )
            if not event or not event.options:
                raise ValueError("Failed to generate valid event with options")
            if previous_event is not None:
                event.event_id = previous_event.event_id
                event.revision = previous_event.revision + 1
                state.current_event_data = event.model_dump()
            state.resume_view = None
            mark_scene_replacement(state)
            if not _persist_generated_event_state(game_loop, game_id, transaction):
                raise StoryGenerationFailure(
                    "Generated story could not be persisted",
                    failure_code=GenerationFailureCode.PERSISTENCE_FAILED,
                )
        except Exception:
            for field in type(before).model_fields:
                setattr(state, field, getattr(before, field))
            game_loop.current_event = previous_event
            raise
        _clear_replaced_cache(session)
        return event


def _clear_replaced_cache(session: Any) -> None:
    """Optional cache maintenance cannot fail an already committed chapter."""
    try:
        session.clear_options_cache()
        session.clear_sse_cache()
    except Exception as exc:
        logger.warning("Replacement cache invalidation failed error_type=%s", type(exc).__name__)


async def stream_regenerate(
    game_loop, game_id: int, session=None, last_event_id: Optional[int] = None,
    *, regeneration_digest: Optional[str] = None,
    source_digest: Optional[str] = None,
):
    """Subscribe to a committed replacement without owning its worker."""
    if session is None:
        from src.api.session_store import GameLoopSession
        session = GameLoopSession(game_loop=game_loop, game_id=game_id)
    async for frame in _stream_daily_regeneration_operation(
        game_loop, game_id, session, last_event_id=last_event_id,
        regeneration_digest=regeneration_digest, source_digest=source_digest,
    ):
        yield frame


@contextmanager
def _retire_stale_edit(session: Any, game_loop: Any) -> Iterator[None]:
    try:
        yield
    except StaleGameState:
        # Another process can confirm a rewind even while this worker is saving.
        if session is not None:
            session_store.remove_if_current(session, game_loop)
        raise


def prepare_story_edit(
    game_loop: Any, game_id: int, *, transport: str, **fields: Any,
) -> tuple[SubscriberWait, Coroutine[Any, Any, tuple[Dict[str, Any], str]]]:
    """The caller records the wait only after its final branch check."""
    segment = fields.get("segment_to_replace")
    entry = "selected_edit" if segment and segment != fields.get("full_story") else "whole_edit"
    # The resolved edit language may differ from the session on both transports.
    language = fields.get("language")
    wait = SubscriberWait(game_loop, transport, entry, language=language)

    def generate() -> tuple[Dict[str, Any], str]:
        with delivery_scope(game_loop, entry, language=language) as delivery, model_phase("prose"):
            result = rewrite_current_story(game_loop, game_id, **fields)
            if delivery.counts.body_source == "existing":
                delivery.claimed = False
                return result, "replayed"
            persisted = result["persisted"]
            delivery.complete_standalone("delivered" if persisted else "preview")
            return result, "generated" if persisted else "preview"

    return wait, asyncio.to_thread(generate)


def rewrite_current_story(
    game_loop,
    game_id: int,
    *,
    session=None,
    validate_world: bool = False,
    replay_only: bool = False,
    **fields: Any,
) -> Dict[str, Any]:
    """Run both transports under the same lock, from source check through publication."""
    from src.game.daily_event_revision import _mutation_lock, rewrite_daily_event_atomically

    edit = StoryEdit(**fields)
    with _get_game_state_lock(game_id), _mutation_lock(game_loop), _retire_stale_edit(session, game_loop):
        state = game_loop.player_state
        original = game_loop.current_event
        daily = is_daily_timeline(state)
        # Legacy weekly previews have no current event, but still belong to
        # the same branch that admitted the request before the stream opened.
        db = get_db()
        saved = db.load_game_state(game_id)
        if saved and (state is None or saved.get("save_branch") != state.save_branch):
            raise StaleGameState("stale_save_branch")
        if original is not None:
            original = original.model_copy(deep=True)
            require_source_snapshot(original, saved, state)
        elif daily:
            raise StoryEditConflict("stale_story_edit")

        # The wrapper can be retired or rebound after the first SSE frame or
        # even during the snapshot read. Check before replay or inference.
        if session is not None and (
            session.retired or session.preview or session.game_id != game_id or session.game_loop is not game_loop
        ):
            raise StoryEditConflict("stale_story_edit")
        if replay_only and session_store.has_pending_preview(game_id, session.user_id):
            raise StoryEditConflict("stale_story_edit")
        if daily and not replay_only:
            event = rewrite_daily_event_atomically(
                game_loop,
                **fields,
                persist_callback=lambda candidate: db.save_game_progress(
                    game_id, candidate, expected_event=original,
                    commit_guard=story_commit_owner(game_loop, session, game_id),
                ),
            )
            if event.revision != original.revision:
                _after_daily_edit(game_id, game_loop, event, session)
            else:
                note_existing()
            story = event.event_description
        elif edit.is_replay(original, state):
            note_existing()
            event = original
            story = event.event_description
        elif replay_only:
            raise StoryEditConflict("stale_story_edit")
        else:
            from src.ai.story_rewriter import RevisionTracker
            from src.game.world_model import WorldModel

            # Old unversioned clients may preview a story with no current event.
            # Building the validation view populates the continuity ledger. A failed
            # draft must not leave even those changes in the live session.
            context = state.model_copy(deep=True) if state else None
            world_model = WorldModel.from_player_state(context) if validate_world and context else None
            tracker = RevisionTracker.for_edit(
                game_loop.ai_generator,
                edit.language,
                daily=False,
                original_story=edit.full_story,
            )
            story = game_loop.ai_generator.rewrite_story_segment(
                generation_tracker=tracker,
                full_story=edit.full_story,
                segment_to_replace=edit.target,
                user_instruction=edit.user_instruction,
                character_settings=context.character_settings if context else {},
                story_context="\n".join(
                    record.get("summary", "") for record in context.round_history[-5:]
                ) if context else "",
                language=edit.language,
                world_model=world_model,
                player_state=context.to_dict() if context else None,
            )
            if not story:
                raise StoryRewriteFailure("empty_rewrite")
            if original is not None:
                options_event = game_loop.ai_generator.generate_options_only(
                    generation_tracker=tracker,
                    story_description=story,
                    player_state=context.to_dict(),
                    character_settings=context.character_settings,
                    language=edit.language,
                )
                if len(options_event.options) < 2 or options_event.event_description != story:
                    raise StoryRewriteFailure("incomplete_rewritten_options")
                if game_loop.current_event != original:
                    raise StoryEditConflict("stale_story_edit")
                require_source_event(original, state.current_event_data)
                persist_rewritten_current_event(
                    game_loop, game_id, story, rewrite_receipt=edit.receipt(original, story),
                    options=options_event.options, session=session,
                )
                if session is not None and session.game_loop is game_loop and not session.retired:
                    session.clear_options_cache()
                    session.clear_sse_cache()
            event = game_loop.current_event
        return {
            "new_story": story,
            "rewritten_story": story,
            "event": event.model_dump() if event else None,
            "request_id": edit.request_id,
            "persisted": event is not None,
        }


def _after_daily_edit(game_id: int, game_loop, event, session) -> None:
    """An optional handoff cannot turn a committed edit into a failed request."""
    from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch

    try:
        invalidate_daily_media_after_event_replacement(game_loop, game_id)
    except Exception as exc:
        logger.warning("Edit media invalidation failed error_type=%s", type(exc).__name__)
    _enqueue_accepted_daily_projection(game_id, event, game_loop.player_state, replacement=True)
    try:
        ensure_daily_recommended_prefetch(
            game_id=game_id, user_id=getattr(session, "user_id", None), game_loop=game_loop,
        )
    except Exception as exc:
        logger.warning("Edit prefetch failed error_type=%s", type(exc).__name__)


def rewrite_error(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, StoryDeliveryUnavailable):
        return exc.status_code, str(exc.detail)
    if isinstance(exc, (StoryEditConflict, StaleGameState, EventGenerationConflict)):
        return 409, "故事版本已更新，请刷新后重新选择要改写的内容。"
    if isinstance(exc, InvalidStoryEdit):
        return 422, "请输入改写要求，并选择唯一的原文片段。"
    if isinstance(exc, StoryRewriteFailure):
        return 503, "Story rewrite is temporarily unavailable. Your original story was not changed."
    logger.warning("Story edit failed error_type=%s", type(exc).__name__)
    return 500, "改写未能保存，请稍后重试。"


async def stream_rewrite(
    game_loop,
    game_id: int,
    full_story: str,
    segment_to_replace: Optional[str],
    user_instruction: str,
    language: str = "zh",
    session=None,
    *,
    event_id: Optional[str] = None,
    revision: Optional[int] = None,
    request_id: Optional[str] = None,
    source_branch: Optional[str] = None,
    replay_only: bool = False,
):
    """Only a committed result can update the reader, including after reconnect."""
    yield make_sse_event("status", {"phase": "rewriting"})
    wait, pending = prepare_story_edit(
        game_loop, game_id, transport="sse",
        session=session, validate_world=True, replay_only=replay_only,
        full_story=full_story, segment_to_replace=segment_to_replace,
        user_instruction=user_instruction, language=language,
        event_id=event_id, revision=revision, request_id=request_id,
    )
    source = "unresolved"
    work = asyncio.create_task(pending)
    try:
        while not work.done():
            done, _ = await asyncio.wait({work}, timeout=HEARTBEAT_INTERVAL)
            if not done:
                yield make_sse_event("status", {"phase": "processing", "heartbeat": True})
        async with story_delivery(session, game_loop, source_branch):
            result, source = work.result()
        wait.finish(source)
    except Exception as exc:
        wait.finish(source, "failed")
        status, message = rewrite_error(exc)
        payload: dict[str, Any] = {"error": message, "status": status}
        if isinstance(exc, StoryDeliveryUnavailable):
            payload["retryable"] = True
        yield make_sse_event("error", payload)
        return
    finally:
        # A disconnected listener must not leave an unobserved asyncio task.
        # A worker already running still finishes under the same game lock.
        if not work.done():
            work.cancel()
    yield make_sse_event("complete", result)
