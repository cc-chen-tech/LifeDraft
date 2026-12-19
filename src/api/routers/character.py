"""Character creation router — generate settings, relationships, attributes, opening story."""

import asyncio
import hashlib
import json
import logging
import threading
import time
from typing import Any, AsyncIterator, Dict, Optional

import openai
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from src.ai.budgets import NarrativeKind, length_correction, resolve_scene_budget
from src.ai.truncation_recovery import AIResponseTruncatedError, TruncationRecovery
from src.api.schemas import (GenerateAttributesRequest,
                             GenerateRelationshipRequest,
                             GenerateSettingRequest,
                             GenerateStoryOriginRequest, OpeningStoryRequest,
                             RelationshipsSummaryRequest)
from src.game.character_creation import CharacterCreator
from src.observability.request_context import bind_current_context

logger = logging.getLogger(__name__)
router = APIRouter()
_story_origin_slots = threading.BoundedSemaphore(4)
_STORY_ORIGIN_ROUTE_TIMEOUT_SECONDS = 50

# ★ 开场故事防重复缓存：{content_hash: {"generating": bool, "result": str, "timestamp": float}}
# P0-正确性修复：key 从 player_name 改为请求内容哈希，
# 同名但设定不同的玩家不再互相命中缓存。
_opening_story_cache: Dict[str, Any] = {}
_cache_lock = threading.Lock()
OPENING_STORY_HEARTBEAT_INTERVAL = 5.0
OPENING_STORY_HARD_TIMEOUT = 180.0
OPENING_STORY_TRUNCATION_MIN_CHARS = 50
# P3-内存修复：缓存命中窗口为 300s，条目超过 2 倍窗口（600s）即淘汰；
# 同时限制总条目数，防止字典无界增长。
OPENING_STORY_CACHE_MAX_AGE = 600.0
OPENING_STORY_CACHE_MAX_ENTRIES = 100


def _build_opening_story_cache_key(req: OpeningStoryRequest) -> str:
    """按请求内容构建缓存 key。

    同名玩家 + 相同设定 → 相同 key（可复用缓存）；
    同名玩家 + 不同设定 → 不同 key（修复缓存串档）。
    """
    payload = {
        "player_name": req.player_name,
        "life_vision": req.life_vision,
        "language": req.language,
        "character_settings": req.character_settings,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _prune_opening_story_cache_locked(now: float) -> None:
    """淘汰过期条目并限制缓存总量（调用方必须持有 _cache_lock）。"""
    expired = [
        key
        for key, entry in _opening_story_cache.items()
        if now - entry.get("timestamp", 0) > OPENING_STORY_CACHE_MAX_AGE
    ]
    for key in expired:
        _opening_story_cache.pop(key, None)
    if len(_opening_story_cache) > OPENING_STORY_CACHE_MAX_ENTRIES:
        oldest = sorted(
            _opening_story_cache.items(),
            key=lambda item: item[1].get("timestamp", 0.0),
        )
        for key, _ in oldest[: len(_opening_story_cache) - OPENING_STORY_CACHE_MAX_ENTRIES]:
            _opening_story_cache.pop(key, None)


def _opening_story_appears_truncated(
    text: str, finish_reason: Optional[str], language: str
) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if finish_reason == "length":
        return True
    if language != "zh" or len(stripped) < OPENING_STORY_TRUNCATION_MIN_CHARS:
        return False
    return TruncationRecovery().detect_truncation(stripped, "stop")


@router.post("/setting")
async def generate_setting(req: GenerateSettingRequest):
    """Generate a character setting (era, age, gender, world, family, relationships, traits)."""
    creator = CharacterCreator(language=req.language)
    try:
        # P2-性能修复：同步 LLM 调用移出事件循环。
        result = await asyncio.to_thread(
            creator.generate_setting,
            setting_type=req.setting_type,
            player_name=req.player_name,
            life_vision=req.life_vision,
            previous_settings=req.previous_settings,
            feedback=req.feedback,
        )
        return result
    except Exception as e:
        logger.error(f"Failed to generate setting '{req.setting_type}': {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/story-origin")
async def generate_story_origin(req: GenerateStoryOriginRequest):
    """Generate one validated date, starting age, and temporal context."""
    creator = CharacterCreator(language=req.language)

    def generate_with_slot():
        if not _story_origin_slots.acquire(blocking=False):
            raise HTTPException(status_code=503, detail="story_origin_busy")
        try:
            return creator.generate_story_origin(
                player_name=req.player_name,
                life_vision=req.life_vision,
                previous_settings=req.previous_settings,
                feedback=req.feedback,
            )
        finally:
            _story_origin_slots.release()

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(generate_with_slot),
            timeout=_STORY_ORIGIN_ROUTE_TIMEOUT_SECONDS,
        )
    except HTTPException:
        raise
    except (asyncio.TimeoutError, openai.APITimeoutError) as exc:
        raise HTTPException(status_code=504, detail="story_origin_generation_timeout") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_story_origin_candidate", "message": str(exc)},
        ) from exc
    except Exception as exc:
        logger.exception("Failed to generate story origin")
        raise HTTPException(status_code=500, detail="story_origin_generation_failed") from exc


@router.post("/relationship")
async def generate_relationship(req: GenerateRelationshipRequest):
    """Generate a single relationship person with rich attributes."""
    creator = CharacterCreator(language=req.language)
    try:
        # P2-性能修复：同步 LLM 调用移出事件循环。
        result = await asyncio.to_thread(
            creator.generate_single_relationship_person,
            player_name=req.player_name,
            life_vision=req.life_vision,
            previous_settings=req.previous_settings,
            existing_people=req.existing_people,
            person_index=req.person_index,
            total_needed=req.total_needed,
            feedback=req.feedback,
        )
        return result
    except Exception as e:
        logger.error(f"Failed to generate relationship person: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/attributes")
async def generate_attributes(req: GenerateAttributesRequest):
    """Generate initial character attributes (energy, mood, knowledge)."""
    creator = CharacterCreator(language=req.language)
    try:
        # P2-性能修复：同步 LLM 调用移出事件循环。
        result = await asyncio.to_thread(
            creator.generate_initial_attributes,
            character_settings=req.character_settings,
            language=req.language,
        )
        return result
    except Exception as e:
        logger.error(f"Failed to generate attributes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/opening-story")
async def generate_opening_story(req: OpeningStoryRequest) -> StreamingResponse:
    """Generate opening story via SSE streaming."""
    cache_key = _build_opening_story_cache_key(req)
    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", req.language)

    # ★ 检查是否正在生成或已有缓存
    with _cache_lock:
        cache_entry = _opening_story_cache.get(cache_key)
        if cache_entry:
            cache_age = time.time() - cache_entry.get("timestamp", 0)

            # 如果正在生成中，但超过 60 秒，认为已失效（可能客户端断开了）
            if cache_entry.get("generating"):
                if cache_age < 60:
                    logger.warning(
                        f"[opening-story] Already generating for {cache_key}, rejecting duplicate request"
                    )
                    raise HTTPException(
                        status_code=409, detail="Opening story generation in progress"
                    )
                else:
                    logger.warning(
                        f"[opening-story] Stale generating state for {cache_key}, resetting..."
                    )
                    # 继续执行，重新生成

            # 如果有缓存结果且不超过 5 分钟，直接返回
            if (
                cache_entry.get("result") and cache_age < 300
                and not length_correction(cache_entry["result"], budget)
            ):
                logger.info(f"[opening-story] Returning cached result for {cache_key}")
                cached_text = cache_entry["result"]

                async def cached_generator() -> AsyncIterator[str]:
                    yield f"event: status\ndata: {json.dumps({'phase': 'cached'}, ensure_ascii=False)}\n\n"
                    yield f"event: story\ndata: {json.dumps(cached_text, ensure_ascii=False)}\n\n"
                    yield f"event: complete\ndata: {json.dumps({'full_story': cached_text}, ensure_ascii=False)}\n\n"

                return StreamingResponse(
                    cached_generator(),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )

        # 标记为正在生成
        _opening_story_cache[cache_key] = {
            "generating": True,
            "result": None,
            "timestamp": time.time(),
        }
        _prune_opening_story_cache_locked(time.time())

    creator = CharacterCreator(language=req.language)

    async def stream_generator() -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        full_text_holder = [""]
        error_holder: list[Optional[str]] = [None]
        timed_out = False
        last_activity = [time.time()]
        finish_reason_holder: list[Optional[str]] = [None]

        def publish(event_type: str, data: Any) -> None:
            """Publish only while the subscriber event loop is still available."""
            if loop.is_closed():
                return
            try:
                loop.call_soon_threadsafe(q.put_nowait, (event_type, data))
            except RuntimeError:
                # The client may disconnect or a timeout test may close the loop
                # before the background provider thread exits.
                return

        def publish_story(text: Optional[str]) -> None:
            if text:
                full_text_holder[0] += text
                last_activity[0] = time.time()
                publish("story", text)

        def run() -> None:
            try:
                stream_response = creator.generate_opening_story(
                    character_settings=req.character_settings,
                    player_name=req.player_name,
                    life_vision=req.life_vision,
                    stream_callback=publish_story,
                )
                if isinstance(stream_response, str):
                    if length_correction(stream_response, budget):
                        error_holder[0] = "Opening story exceeds length limit"
                        return
                    # Completion is authoritative. Preview chunks alone must never
                    # enter the replay cache after a provider error or interruption.
                    if not full_text_holder[0]:
                        publish_story(stream_response)
                    full_text_holder[0] = stream_response
                    return

                # Legacy iterators and local fallbacks have no validated preview.
                legacy_parts = []
                for chunk in stream_response:
                    if hasattr(chunk, "choices") and len(chunk.choices) > 0:
                        if getattr(chunk.choices[0], "finish_reason", None):
                            finish_reason_holder[0] = chunk.choices[0].finish_reason
                        legacy_parts.append(getattr(chunk.choices[0].delta, "content", None) or "")
                    elif isinstance(chunk, str):
                        # A local fallback is a single complete string, never a
                        # suffix for an interrupted provider response.
                        if full_text_holder[0] or legacy_parts:
                            error_holder[0] = "Opening story appears truncated"
                            return
                        legacy_parts.append(chunk)
                        finish_reason_holder[0] = "stop"
                        break
                legacy_story = "".join(legacy_parts)
                if length_correction(legacy_story, budget):
                    error_holder[0] = "Opening story exceeds length limit"
                elif legacy_story and finish_reason_holder[0] != "stop":
                    error_holder[0] = "Opening story appears truncated"
                else:
                    publish_story(legacy_story)
            except AIResponseTruncatedError:
                error_holder[0] = "Opening story appears truncated"
            except Exception as exc:
                logger.warning("Opening story stream failed (%s)", type(exc).__name__)
                error_holder[0] = "Opening story generation failed"
            finally:
                publish("__done__", None)

        # Immediate status so client knows connection is alive
        yield f"event: status\ndata: {json.dumps({'phase': 'preparing'}, ensure_ascii=False)}\n\n"

        thread = threading.Thread(target=bind_current_context(run), daemon=True)
        thread.start()

        next_heartbeat = time.time() + OPENING_STORY_HEARTBEAT_INTERVAL

        while True:
            try:
                wait_time = max(0.1, next_heartbeat - time.time())
                event_type, data = await asyncio.wait_for(q.get(), timeout=wait_time)
            except (asyncio.TimeoutError, TimeoutError):
                now = time.time()
                if thread.is_alive() and now - last_activity[0] < OPENING_STORY_HARD_TIMEOUT:
                    next_heartbeat = now + OPENING_STORY_HEARTBEAT_INTERVAL
                    yield f"event: status\ndata: {json.dumps({'phase': 'writing'}, ensure_ascii=False)}\n\n"
                    await asyncio.sleep(0.1)
                    continue
                timed_out = True
                break

            if event_type == "__done__":
                break
            yield f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            next_heartbeat = time.time() + OPENING_STORY_HEARTBEAT_INTERVAL

        # ★ 线程通常已完成，最多等0.1秒（原为5秒，导致不必要的延迟）
        thread.join(timeout=0.1)

        # Finalize the cache before yielding. A client can disconnect as soon
        # as it sees an error, so no event may suspend while holding the lock.
        story = full_text_holder[0]
        error = "Generation timeout" if timed_out else error_holder[0]
        if not error and _opening_story_appears_truncated(
            story, finish_reason_holder[0], req.language
        ):
            error = "Opening story appears truncated"
        if not error and not story.strip():
            error = "Opening story stream completed without story text"
        with _cache_lock:
            _opening_story_cache[cache_key] = {
                "generating": False,
                "result": None if error else story,
                "timestamp": time.time(),
            }
            _prune_opening_story_cache_locked(time.time())

        if error:
            yield f"event: error\ndata: {json.dumps({'error': error}, ensure_ascii=False)}\n\n"
            return

        # Send complete event with full text
        yield f"event: complete\ndata: {json.dumps({'full_story': story}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/relationships-summary")
async def generate_relationships_summary(req: RelationshipsSummaryRequest):
    """Generate a narrative summary of all relationships."""
    creator = CharacterCreator(language=req.language)
    try:
        result = creator.generate_relationships_summary(
            player_name=req.player_name,
            life_vision=req.life_vision,
            previous_settings=req.previous_settings,
            key_people=req.key_people,
        )
        return {"relationships_description": result}
    except Exception as e:
        logger.error(f"Failed to generate relationships summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))
