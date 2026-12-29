"""Character creation router — generate settings, relationships, attributes, opening story."""

import asyncio
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import Future
from typing import Any, AsyncIterator, Callable, Dict, NamedTuple, Optional

import openai
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from config.settings import settings
from src.ai.narrative_body import is_plain_narrative
from src.ai.professional_risk import (
    find_unsafe_professional_claims,
    guard_display_claims,
)
from src.ai.story_cache import contains_interface_instruction
from src.ai.budgets import NarrativeBudget, NarrativeKind, length_correction, resolve_scene_budget
from src.ai.truncation_recovery import AIResponseTruncatedError, TruncationRecovery
from src.api.schemas import (GenerateAttributesRequest,
                             GenerateRelationshipRequest,
                             GenerateSettingRequest,
                             GenerateStoryOriginRequest, OpeningStoryRequest,
                             RelationshipsSummaryRequest)
from src.game.character_creation import CharacterCreator
from src.observability.request_context import bind_current_context
from src.observability.story_policy_shadow import observe_story
from src.observability.story_delivery import SubscriberWait, delivery_scope, model_phase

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


def _prune_opening_story_cache_locked(now: float, *, reserve: int = 0) -> None:
    """淘汰过期条目并限制缓存总量（调用方必须持有 _cache_lock）。"""
    expired = [
        key
        for key, entry in _opening_story_cache.items()
        if now - entry.get("timestamp", 0) > OPENING_STORY_CACHE_MAX_AGE
        and not (entry.get("job") and entry["job"].active())
    ]
    for key in expired:
        _opening_story_cache.pop(key, None)
    overflow = len(_opening_story_cache) + reserve - OPENING_STORY_CACHE_MAX_ENTRIES
    if overflow > 0:
        oldest = sorted(
            ((k, v) for k, v in _opening_story_cache.items() if not (v.get("job") and v["job"].active())),
            key=lambda item: item[1].get("timestamp", 0.0),
        )
        for key, _ in oldest[:overflow]:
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


def _opening_frame(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


_OPENING_CLAIM = "Opening story contains an unresolved professional guarantee"


def _opening_error(
    story: str, budget: NarrativeBudget, finish_reason: Optional[str] = None,
    *, phase: str = "assembled",
) -> Optional[str]:
    error = _check_opening(story, budget, finish_reason)
    observe_story(
        story, entry="opening", phase=phase, old_action="reject" if error else "accept",
        language=budget.language, budget=budget,
    )
    return error


def _check_opening(
    story: str, budget: NarrativeBudget, finish_reason: Optional[str]
) -> Optional[str]:
    if not is_plain_narrative(story, "opening_story"):
        return "Opening story stream completed without story text"
    if length_correction(story, budget):
        return "Opening story exceeds length limit"
    if _opening_story_appears_truncated(story, finish_reason, budget.language):
        return "Opening story appears truncated"
    if contains_interface_instruction(story):
        return "Opening story contains an interface instruction"
    if find_unsafe_professional_claims(story):
        return _OPENING_CLAIM
    return None


class _OpeningResult(NamedTuple):
    story: str
    error: Optional[str]
    used_fallback: bool = False


class _OpeningJob:
    """A producer owns the cache slot independently of the first subscriber."""

    def __init__(self, key: str, timeout: float) -> None:
        self.key = key
        self.ticket = object()
        self._settled = False
        self.used_fallback = False
        self.deadline = time.monotonic() + timeout
        self.result: Future[tuple[str, Optional[str]]] = Future()

    def active(self) -> bool:
        return time.monotonic() < self.deadline

    def finish(self, story: str, error: Optional[str], *, used_fallback: bool = False) -> None:
        with _cache_lock:
            if self._settled:
                return
            self._settled = True
            if _opening_story_cache.get(self.key, {}).get("job") is not self:
                error = "Opening story request superseded"
            else:
                if not self.active():
                    error = "Generation timeout"
                # A local outage response belongs to current waiters only. A new
                # request must be able to reach the provider once it recovers.
                self.used_fallback = used_fallback and not error
                _opening_story_cache[self.key] = {
                    "ticket": self.ticket,
                    "timestamp": time.time(),
                    "generating": False,
                    "result": None if error or used_fallback else story,
                }
        # Future callbacks run synchronously. Release the cache lock first so
        # a woken subscriber can immediately read or retry the committed entry.
        self.result.set_result(("" if error else story, error))


def _cached_opening(key: str, budget: NarrativeBudget) -> Optional[str]:
    """Only a valid, completed response can be replayed. Caller holds _cache_lock."""
    entry = _opening_story_cache.get(key, {})
    result = entry.get("result")
    if (
        not entry.get("generating")
        and isinstance(result, str)
        and time.time() - entry.get("timestamp", 0) < 300
    ):
        if _opening_error(result, budget, phase="cache_read"):
            entry["result"] = None
            return None
        return result
    return None


def _produce_opening(
    req: OpeningStoryRequest,
    budget: NarrativeBudget,
    preview: Callable[[str], None],
    deadline: float,
) -> _OpeningResult:
    creator = CharacterCreator(language=req.language)
    visible = ""

    def publish(fragment: str) -> None:
        nonlocal visible
        if fragment:
            visible += fragment
            preview(fragment)

    def finish(story: str, reason: Optional[str] = None) -> _OpeningResult:
        if not story.startswith(visible):
            return _OpeningResult("", "Opening story preview changed")
        # Check the raw ending before adding any caution. Never correct a
        # malformed, oversized or unfinished response into a success.
        if find_unsafe_professional_claims(story) and _check_opening(story, budget, reason) == _OPENING_CLAIM:
            observe_story(
                story, entry="opening", phase="normalize", old_action="normalize",
                language=budget.language, budget=budget, protected_prefix=visible,
            )
            guarded = guard_display_claims(story, req.language, checked_opening=True)
            if guarded is None:
                return _OpeningResult("", _opening_error(story, budget, reason))
            story = guarded
            if not story.startswith(visible):
                return _OpeningResult("", "Opening story preview changed")
        return _OpeningResult(story, _opening_error(story, budget, reason))

    response = creator.generate_opening_story(
        character_settings=req.character_settings,
        player_name=req.player_name,
        life_vision=req.life_vision,
        stream_callback=publish,
        request_deadline=deadline,
        preview_only=True,
    )
    if isinstance(response, str):
        return finish(response)
    if visible:
        return _OpeningResult("", "Opening story appears truncated")

    # An iterator must finish normally. Never append a local fallback to a cut response.
    parts: list[str] = []
    finish_reason = None
    for chunk in response:
        if isinstance(chunk, str):
            # CharacterCreator returns exactly one plain text item on an initial outage.
            if parts or next(response, None) is not None:
                return _OpeningResult("", "Opening story appears truncated")
            return _OpeningResult(chunk, _opening_error(chunk, budget), used_fallback=True)
        if getattr(chunk, "choices", None):
            choice = chunk.choices[0]
            finish_reason = getattr(choice, "finish_reason", None) or finish_reason
            parts.append(getattr(choice.delta, "content", None) or "")
    story = "".join(parts)
    if story and finish_reason != "stop":
        return _OpeningResult("", "Opening story appears truncated")
    return finish(story, finish_reason)


async def _opening_frames(
    req: OpeningStoryRequest, key: str, budget: NarrativeBudget
) -> AsyncIterator[str]:
    wait = SubscriberWait(budget, "sse", "opening", configured_model=settings.OPENAI_MODEL)
    with _cache_lock:
        cached = _cached_opening(key, budget)
    if cached:
        yield _opening_frame("status", {"phase": "cached"})
        yield _opening_frame("story", cached)
        wait.finish("existing")
        yield _opening_frame("complete", {"full_story": cached})
        return

    # No work or reservation exists until the consumer actually asks for more.
    yield _opening_frame("status", {"phase": "preparing"})
    with _cache_lock:
        cached = _cached_opening(key, budget)
        job: Optional[_OpeningJob] = _opening_story_cache.get(key, {}).get("job")
        owner = cached is None and (job is None or not job.active())
        if owner:
            _prune_opening_story_cache_locked(time.time(), reserve=1)
            if len(_opening_story_cache) < OPENING_STORY_CACHE_MAX_ENTRIES:
                job = _OpeningJob(key, min(
                    OPENING_STORY_HARD_TIMEOUT,
                    budget.total_deadline_seconds or OPENING_STORY_HARD_TIMEOUT,
                ))
                _opening_story_cache[key] = {
                    "job": job, "generating": True, "timestamp": time.time(), "result": None,
                }
            else:
                job = None

    if cached:
        yield _opening_frame("story", cached)
        wait.finish("existing")
        yield _opening_frame("complete", {"full_story": cached})
        return
    if job is None:
        wait.finish("unresolved", "failed")
        yield _opening_frame("error", {"error": "Opening story capacity reached"})
        return

    loop = asyncio.get_running_loop()
    events: asyncio.Queue[Optional[str]] = asyncio.Queue()
    disconnected = threading.Event()

    def notify(text: Optional[str]) -> None:
        if disconnected.is_set():
            return
        try:
            loop.call_soon_threadsafe(events.put_nowait, text)
        except RuntimeError:
            # The request loop may already be closed. The cache still belongs to the producer.
            pass

    def produce(producer: _OpeningJob) -> None:
        if not producer.active():
            producer.finish("", "Generation timeout")
            return
        with delivery_scope(budget, "opening") as delivery, model_phase("prose"):
            result = _OpeningResult("", "Opening story generation failed")
            try:
                result = _produce_opening(req, budget, notify, producer.deadline)
            except AIResponseTruncatedError:
                result = _OpeningResult("", "Opening story appears truncated")
            except Exception as exc:
                logger.warning("Opening story stream failed (%s)", type(exc).__name__)
            finally:
                producer.finish(result.story, result.error, used_fallback=result.used_fallback)
                # A waiter timeout or replacement may already have won the cache slot.
                _, final_error = producer.result.result()
                delivery.complete_standalone(
                    "failed" if final_error else "ready", template=producer.used_fallback
                )

    # Each connection gets its own terminal notification. Cancelling a waiter
    # must never cancel the shared generation or strand a completed response.
    job.result.add_done_callback(lambda _: notify(None))
    thread = None
    if owner and not job.active():
        job.finish("", "Generation timeout")
    elif owner:
        try:
            thread = threading.Thread(target=bind_current_context(produce, job), daemon=True)
            thread.start()
        except RuntimeError:
            job.finish("", "Opening story generation failed")

    source = "generated" if owner else "shared"
    shown = ""
    try:
        while True:
            remaining = job.deadline - time.monotonic()
            try:
                item = await asyncio.wait_for(events.get(), timeout=min(remaining, OPENING_STORY_HEARTBEAT_INTERVAL))
            except (asyncio.TimeoutError, TimeoutError):
                if not job.result.done() and job.active() and (thread is None or thread.is_alive()):
                    yield _opening_frame("status", {"phase": "writing"})
                    await asyncio.sleep(0.1)
                    continue
                # A slow reader can wake after an on-time producer has committed.
                # Use the already settled result if it won this race.
                job.finish("", "Generation timeout")
                break

            if item is None:
                break
            # A fast worker may already have committed the same preview. A
            # different producer's ticket must never extend this connection.
            with _cache_lock:
                entry = _opening_story_cache.get(key, {})
                current = entry.get("job") is job or entry.get("ticket") is job.ticket
            if current and job.active() and item and not contains_interface_instruction(shown + item):
                shown += item
                yield _opening_frame("story", item)
    finally:
        disconnected.set()

    story, error = await asyncio.shield(asyncio.wrap_future(job.result))
    if error or not story.startswith(shown):
        wait.finish(source, "timeout" if error == "Generation timeout" else "failed")
        yield _opening_frame("error", {"error": error or "Opening story preview changed"})
        return
    if story != shown:
        yield _opening_frame("story", story[len(shown):])
    complete: Dict[str, Any] = {"full_story": story}
    if job.used_fallback:
        complete["used_fallback"] = True
    wait.finish(source)
    yield _opening_frame("complete", complete)


@router.post("/opening-story")
async def generate_opening_story(req: OpeningStoryRequest) -> StreamingResponse:
    """Generate opening story via SSE streaming."""
    key = _build_opening_story_cache_key(req)
    budget = resolve_scene_budget(NarrativeKind.OPENING, "expert", req.language)
    with _cache_lock:
        entry = _opening_story_cache.get(key, {})
        # A legacy marker has no producer to subscribe to.
        if entry.get("generating") and not entry.get("job") and time.time() - entry.get("timestamp", 0) < 60:
            raise HTTPException(status_code=409, detail="Opening story generation in progress")
    return StreamingResponse(
        _opening_frames(req, key, budget),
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
