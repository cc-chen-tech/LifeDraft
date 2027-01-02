"""Durable event generation endpoints (SSE and synchronous fallback)."""

import asyncio
import logging
import os
import threading
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.api.deps import get_current_user_optional, require_session as _require_session  # noqa: N813
from src.api.routers.gameplay.sse_helpers import (
    get_or_start_round_event_generation,
    replay_cached_then_complete,
    return_existing_event,
    stream_round_event,
    wait_for_demanded_daily_prefetch,
    wait_for_event_generation,
)
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.chapter_access import quota_error, require_generation_credit
from src.services.membership import QuotaExhausted
from src.api.services.generation_snapshot import STALE, GenerationSnapshot, require_current_event
from src.game.weekly_choices import weekly_slot_blocked
from src.observability.story_delivery import SubscriberWait, operation_source

logger = logging.getLogger(__name__)
router = APIRouter()


def _require_resume_view_acknowledged(game_loop) -> None:
    resume_view = getattr(game_loop.player_state, "resume_view", None)
    phase = resume_view.get("phase") if isinstance(resume_view, dict) else None
    if phase in {"result", "summary", "ending"}:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "saved_view_pending",
                "message": "A saved result is still awaiting explicit continuation.",
            },
        )
    if weekly_slot_blocked(game_loop.player_state, checking_publication=True):
        raise HTTPException(
            status_code=409, detail={"error": "weekly_slot_conflict", "message": STALE},
        )


@router.post("/{game_id}/resume-view/acknowledge")
async def acknowledge_resume_view(
    game_id: int,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Clear an exact saved result only after the user explicitly continues."""
    session = _require_session(game_id, user_id)
    try:
        transaction = await asyncio.to_thread(GenerationSnapshot.start, session.game_loop, game_id, session)
    except EventGenerationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    player_state = transaction.draft.player_state
    if player_state is None:
        raise HTTPException(status_code=409, detail="Game state is unavailable")
    resume_view = getattr(player_state, "resume_view", None)
    phase = resume_view.get("phase") if isinstance(resume_view, dict) else None
    if phase not in {None, "result", "summary"}:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot acknowledge resume view in phase: {phase}",
        )

    player_state.resume_view = None
    try:
        if not await asyncio.to_thread(transaction.save, player_state):
            raise HTTPException(status_code=503, detail="Could not save acknowledgement")
    except EventGenerationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"acknowledged": True}


async def _require_saved_event(
    game_loop: Any, game_id: int, session: Any, event: Any, wait: SubscriberWait, source: str,
    *, regeneration_digest: Optional[str] = None,
) -> None:
    try:
        await asyncio.to_thread(
            require_current_event, game_loop, game_id, session, event,
            regeneration_digest=regeneration_digest,
        )
    except EventGenerationConflict as exc:
        wait.finish(source, "failed")
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class SSEConnectionManager:
    """Bound concurrent SSE subscribers without owning generation jobs."""

    def __init__(self, max_per_user: int = 3, max_global: int = 1000):
        self.max_per_user = max_per_user
        self.max_global = max_global
        self._user_connections: dict[str, int] = {}
        self._global_count = 0
        self._lock = threading.Lock()

    def acquire(self, user_id: str) -> bool:
        with self._lock:
            if self._global_count >= self.max_global:
                return False
            user_count = self._user_connections.get(user_id, 0)
            if user_count >= self.max_per_user:
                return False
            self._user_connections[user_id] = user_count + 1
            self._global_count += 1
            return True

    def release(self, user_id: str) -> None:
        with self._lock:
            user_count = self._user_connections.get(user_id, 0)
            if user_count <= 0:
                return
            self._user_connections[user_id] = user_count - 1
            self._global_count -= 1
            if self._user_connections[user_id] == 0:
                del self._user_connections[user_id]


sse_manager = SSEConnectionManager()


def _is_api_contract_probe(request: Request) -> bool:
    """Identify explicitly marked route probes without blocking real E2E flows."""
    if os.getenv("E2E_CONTRACT_PROBE_FAST") != "1":
        return False
    return request.headers.get("x-e2e-contract-probe") == "1"


def _parse_last_event_id(request: Request) -> Optional[int]:
    value = request.headers.get("Last-Event-ID")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Last-Event-ID") from exc


@router.get("/{game_id}/event")
async def generate_event(
    game_id: int,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Subscribe to the current round's durable event-generation operation."""
    if _is_api_contract_probe(request):
        raise HTTPException(
            status_code=422,
            detail="API contract probe should not trigger event generation",
        )

    user_id_str = str(user_id) if user_id is not None else "anonymous"
    if not sse_manager.acquire(user_id_str):
        raise HTTPException(status_code=429, detail="Too many SSE connections")

    async def wrap_with_release(stream):
        try:
            async for item in stream:
                yield item
        finally:
            sse_manager.release(user_id_str)

    try:
        session = _require_session(game_id, user_id)
        game_loop = session.game_loop
        _require_resume_view_acknowledged(game_loop)
        last_event_id = _parse_last_event_id(request)

        if game_loop.is_game_over():
            raise HTTPException(status_code=400, detail="Game is already over")

        event = game_loop.current_event
        if event and event.options:
            wait = SubscriberWait(game_loop, "sse")
            source = "replayed" if last_event_id is not None else "existing"
            await _require_saved_event(game_loop, game_id, session, event, wait, source)
            try:
                from src.services.daily_recommended_prefetch import (
                    ensure_daily_recommended_prefetch,
                )

                ensure_daily_recommended_prefetch(
                    game_id=game_id,
                    user_id=user_id,
                    game_loop=game_loop,
                )
            except Exception:
                logger.exception("Failed to resume daily recommended prefetch")
            if last_event_id is not None:
                stream = replay_cached_then_complete(
                    session, last_event_id, event, game_loop=game_loop, game_id=game_id, wait=wait
                )
            else:
                stream = return_existing_event(
                    event, game_loop=game_loop, game_id=game_id, session=session, wait=wait
                )
        else:
            await require_generation_credit(user_id, game_loop)
            stream = stream_round_event(
                game_loop,
                game_id,
                session,
                last_event_id,
            )

        return StreamingResponse(
            wrap_with_release(stream),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except Exception:
        sse_manager.release(user_id_str)
        raise


@router.post("/{game_id}/event-sync")
async def generate_event_sync(
    game_id: int,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Wait for the same durable operation used by SSE subscribers."""
    if _is_api_contract_probe(request):
        raise HTTPException(
            status_code=422,
            detail="API contract probe should not trigger event generation",
        )

    session = _require_session(game_id, user_id)
    game_loop = session.game_loop
    _require_resume_view_acknowledged(game_loop)

    if game_loop.is_game_over():
        raise HTTPException(status_code=400, detail="Game is already over")

    wait = SubscriberWait(game_loop, "sync")
    event = game_loop.current_event
    if event and event.options:
        await _require_saved_event(game_loop, game_id, session, event, wait, "existing")
        try:
            from src.services.daily_recommended_prefetch import (
                ensure_daily_recommended_prefetch,
            )

            ensure_daily_recommended_prefetch(
                game_id=game_id,
                user_id=user_id,
                game_loop=game_loop,
            )
        except Exception:
            logger.exception("Failed to resume daily recommended prefetch")
        wait.finish("existing")
        return event.model_dump()

    await require_generation_credit(user_id, game_loop)
    try:
        prefetched_event = await wait_for_demanded_daily_prefetch(game_loop, game_id)
    except asyncio.TimeoutError as exc:
        wait.finish("prefetch", "timeout")
        raise HTTPException(
            status_code=504,
            detail="Recommended next-day generation is still running; reconnect to continue waiting",
        ) from exc
    if prefetched_event is not None:
        await _require_saved_event(game_loop, game_id, session, prefetched_event, wait, "prefetch")
        wait.finish("prefetch")
        return prefetched_event.model_dump()

    try:
        operation, started = get_or_start_round_event_generation(game_loop, game_id, session)
    except EventGenerationConflict as exc:
        wait.finish("unresolved", "failed")
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    source = operation_source(operation, started)
    try:
        snapshot = await wait_for_event_generation(operation)
    except asyncio.TimeoutError as exc:
        wait.finish(source, "timeout")
        raise HTTPException(
            status_code=504,
            detail="Event generation is still running; reconnect to continue waiting",
        ) from exc

    if snapshot.replayed:
        source = "replayed"
    if snapshot.status == "failed":
        wait.finish(source, "failed")
        if (snapshot.failure or {}).get("code") == QuotaExhausted.code:
            raise quota_error()
        stale = (snapshot.failure or {}).get("code") == "STALE_EVENT_REVISION"
        raise HTTPException(
            status_code=409 if stale else 503,
            detail=snapshot.error or "Event generation failed",
        )
    if snapshot.result is None:
        wait.finish(source, "failed")
        raise HTTPException(status_code=503, detail="Event generation returned no result")
    await _require_saved_event(
        game_loop, game_id, session, snapshot.result, wait, source,
        regeneration_digest=operation.key.regeneration_digest,
    )
    wait.finish(source)
    return snapshot.result.model_dump()
