"""Choice processing endpoints (SSE streaming and sync fallback).

This module provides endpoints for processing player choices:
- POST /{game_id}/choice: SSE streaming choice processing
- POST /{game_id}/custom-choice: SSE streaming custom choice
- POST /{game_id}/choice-sync: Non-streaming fallback for mobile
- POST /{game_id}/custom-choice-sync: Non-streaming custom choice fallback
"""

import asyncio
import logging
from typing import Any, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from src.ai.story_exceptions import StoryContinuationFailure
from src.api.deps import (
    get_current_user_optional,
    get_db,
    require_session as _require_session,
    requested_story_source,
    story_action_loop,
)  # noqa: N813
from src.api.routers.gameplay.events import _parse_last_event_id
from src.api.routers.gameplay.sse_helpers import _get_game_state_lock, _settle_daily_choice, stream_choice
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.chapter_access import quota_error, require_choice_credit
from src.api.services.generation_snapshot import STALE
from src.api.services.session_service import StoryDeliveryUnavailable, story_delivery
from src.api.services.weekly_choice import WeeklyChoice, settle_weekly_choice
from src.api.session_store import GameLoopSession, session_store
from src.api.schemas import CustomChoiceRequest, MakeChoiceRequest
from src.database.models import SessionLocal
from src.game.daily_timeline import is_daily_timeline
from src.observability.story_delivery import SubscriberWait
from src.services.story_sleep import sleep_mode_available
from src.services.membership import QuotaExhausted

logger = logging.getLogger(__name__)
router = APIRouter()


def _retryable_continuation_error(exc: StoryContinuationFailure) -> HTTPException:
    """Expose a failed choice generation without discarding its current event."""
    return HTTPException(
        status_code=503,
        detail={
            "error": "story_continuation_failed",
            "message": str(exc),
        },
    )


def _is_choice_already_processed(exc: HTTPException) -> bool:
    detail = exc.detail
    if isinstance(detail, dict):
        return detail.get("error") == "choice_already_processed"
    return "choice_already_processed" in str(detail)


def _restore_current_event_if_needed(
    game_loop, game_id: int, user_id: Optional[int], *, bound_owner: Optional[GameLoopSession] = None,
) -> bool:
    """Restore current_event from database if it's None.

    Returns:
        True if event was restored or already exists, False if restoration failed.

    Raises:
        HTTPException: If no event can be found or restored.
    """
    if game_loop.current_event is not None:
        return True

    logger.warning(
        f"current_event is None for game_id={game_id}, attempting to restore from database"
    )
    try:
        db = get_db()
        state_data = db.load_saved_game(game_id, user_id)  # type: ignore[arg-type]
        # A weekly replay can fail here before a settlement worker even starts.
        if bound_owner is not None:
            if (
                bound_owner.retired or bound_owner.preview is not None
                or bound_owner.game_loop is not game_loop or game_loop.player_state is None
            ):
                raise HTTPException(status_code=409, detail=STALE)
            if state_data and state_data.get("save_branch") != game_loop.player_state.save_branch:
                session_store.remove_if_current(bound_owner, game_loop)
                raise HTTPException(status_code=409, detail=STALE)
        if state_data and state_data.get("current_event_data"):
            from src.ai.models import GameEvent

            if game_loop.player_state.current_event_data != state_data["current_event_data"]:
                raise HTTPException(status_code=409, detail=STALE)
            game_loop.current_event = GameEvent(**state_data["current_event_data"])
            logger.info(f"Restored current_event from database for game_id={game_id}")
            return True

        # If no current_event_data, check if there are recent choice records
        # This means the choice was already processed
        day_history = state_data.get("day_history", []) if state_data else []
        if day_history:
            logger.info(
                "No current_event but found %s daily records for game_id=%s",
                len(day_history),
                game_id,
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "choice_already_processed",
                    "message": "Choice was already processed. The next day can be generated safely.",
                },
            )
        round_history = state_data.get("round_history", []) if state_data else []
        if round_history:
            logger.info(
                f"No current_event but found {len(round_history)} round records for game_id={game_id}, choice likely already processed"
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "choice_already_processed",
                    "message": "Choice was already processed. Please continue to next round.",
                },
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to restore current_event: {e}")

    raise HTTPException(status_code=400, detail="No current event. Generate an event first.")


def _weekly_request(
    game_loop: Any, game_id: int, user_id: Optional[int],
    req: Union[MakeChoiceRequest, CustomChoiceRequest], cursor: Optional[int] = None,
    *, bound_owner: Optional[GameLoopSession], source_digest: Optional[str], sync: bool = False,
) -> WeeklyChoice:
    try:
        _restore_current_event_if_needed(game_loop, game_id, user_id, bound_owner=bound_owner)
    except HTTPException as exc:
        # Anonymous sync probes historically return 422. SSE keeps the
        # original transport status and only owners may recover a receipt.
        if user_id is None and sync and exc.status_code == 400:
            raise HTTPException(status_code=422, detail=exc.detail) from exc
        if user_id is None or not _is_choice_already_processed(exc):
            raise
    current = game_loop.current_event
    event = current.model_copy(deep=True) if current is not None else None
    return WeeklyChoice(
        event,
        option_index=req.option_index if isinstance(req, MakeChoiceRequest) else None,
        custom_text=req.custom_text if isinstance(req, CustomChoiceRequest) else None,
        event_id=req.event_id,
        revision=req.revision,
        reconnect=cursor is not None, source_digest=source_digest,
    )


def _require_sleep_choice(
    user_id: Optional[int], req: MakeChoiceRequest, daily: bool, source_digest: Optional[str],
) -> None:
    with SessionLocal() as db:
        if not sleep_mode_available(db, user_id):
            raise HTTPException(403, detail={
                "code": "SLEEP_MODE_UNAVAILABLE", "message": "睡眠模式是会员功能",
            })
    if not daily or not req.event_id or req.revision is None or not source_digest:
        raise HTTPException(409, detail=STALE)


@router.post("/{game_id}/choice")
async def make_choice(
    game_id: int,
    req: MakeChoiceRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Process a player choice via SSE streaming (story continuation + post-processing).

    Supports reconnection via Last-Event-ID header for mobile network resilience.
    """
    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request)
    daily_mode = is_daily_timeline(game_loop.player_state)
    if req.sleep_mode:
        await asyncio.to_thread(_require_sleep_choice, user_id, req, daily_mode, source_digest)
    last_event_id = _parse_last_event_id(request)
    await require_choice_credit(user_id, game_loop, req.event_id, last_event_id)
    weekly = None if daily_mode else _weekly_request(
        game_loop, game_id, user_id, req, last_event_id, bound_owner=session, source_digest=source_digest,
    )

    if (game_loop.current_event is not None
            and (not daily_mode or game_loop.current_event.event_id == req.event_id)
            and req.option_index >= len(game_loop.current_event.options)):
        raise HTTPException(status_code=400, detail="Invalid option index")

    if daily_mode and last_event_id is None:
        session.clear_sse_cache()
        session.clear_options_cache()

    return StreamingResponse(
        stream_choice(
            game_loop,
            req.option_index,
            game_id,
            session,
            last_event_id,
            event_id=req.event_id,
            revision=req.revision,
            weekly_request=weekly, source_digest=source_digest,
            source_branch=source_branch,
            sleep_mode=req.sleep_mode,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{game_id}/custom-choice")
async def make_custom_choice(
    game_id: int,
    req: CustomChoiceRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Process a custom player choice via SSE streaming.

    Supports reconnection via Last-Event-ID header for mobile network resilience.
    """
    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request)
    if is_daily_timeline(game_loop.player_state):
        raise HTTPException(status_code=409, detail="custom_choice_disabled")
    last_event_id = _parse_last_event_id(request)
    await require_choice_credit(user_id, game_loop, req.event_id, last_event_id)
    weekly = _weekly_request(
        game_loop, game_id, user_id, req, last_event_id, bound_owner=session, source_digest=source_digest,
    )

    return StreamingResponse(
        stream_choice(
            game_loop,
            0,
            game_id,
            session,
            last_event_id,
            is_custom=True,
            custom_text=req.custom_text,
            weekly_request=weekly, source_digest=source_digest,
            source_branch=source_branch,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _weekly_choice_sync(
    game_loop: Any, game_id: int, session: Any, weekly: WeeklyChoice, source_branch: Optional[str],
) -> dict[str, Any]:
    wait = SubscriberWait(game_loop, "sync", weekly.entry)

    def run() -> dict[str, Any]:
        with _get_game_state_lock(game_id):
            return settle_weekly_choice(game_loop, game_id, session, weekly, wait=wait)

    try:
        async with story_delivery(session, game_loop, source_branch):
            result = await asyncio.to_thread(run)
    except StoryContinuationFailure as exc:
        wait.finish(outcome="failed")
        raise _retryable_continuation_error(exc) from exc
    except (ValueError, EventGenerationConflict) as exc:
        wait.finish(outcome="failed")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        wait.finish(outcome="failed")
        raise StoryDeliveryUnavailable() from exc
    except Exception:
        wait.finish(outcome="failed")
        raise
    wait.finish()
    return result


@router.post("/{game_id}/choice-sync")
async def make_choice_sync(
    game_id: int,
    req: MakeChoiceRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Process a player choice (non-streaming fallback for mobile)."""
    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request)
    daily_mode = is_daily_timeline(game_loop.player_state)
    if req.sleep_mode:
        await asyncio.to_thread(_require_sleep_choice, user_id, req, daily_mode, source_digest)
    await require_choice_credit(user_id, game_loop, req.event_id)
    weekly = None if daily_mode else _weekly_request(
        game_loop, game_id, user_id, req, bound_owner=session, source_digest=source_digest, sync=True,
    )

    if (game_loop.current_event is not None
            and (not daily_mode or game_loop.current_event.event_id == req.event_id)
            and req.option_index >= len(game_loop.current_event.options)):
        raise HTTPException(status_code=400, detail="Invalid option index")

    if weekly is not None:
        return await _weekly_choice_sync(game_loop, game_id, session, weekly, source_branch)

    def run():
        with _get_game_state_lock(game_id):
            return _settle_daily_choice(
                game_loop, game_id, event_id=req.event_id, revision=req.revision,
                option_index=req.option_index, session=session, source_digest=source_digest,
                sleep_mode=req.sleep_mode,
            )

    try:
        async with story_delivery(session, game_loop, source_branch):
            return await asyncio.to_thread(run)
    except QuotaExhausted as exc:
        raise quota_error() from exc
    except StoryContinuationFailure as exc:
        raise _retryable_continuation_error(exc) from exc
    except (ValueError, EventGenerationConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise StoryDeliveryUnavailable() from exc


@router.post("/{game_id}/custom-choice-sync")
async def make_custom_choice_sync(
    game_id: int,
    req: CustomChoiceRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Process a custom player choice (non-streaming fallback for mobile)."""
    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request)

    if is_daily_timeline(game_loop.player_state):
        raise HTTPException(status_code=409, detail="custom_choice_disabled")
    await require_choice_credit(user_id, game_loop, req.event_id)
    weekly = _weekly_request(
        game_loop, game_id, user_id, req, bound_owner=session, source_digest=source_digest, sync=True,
    )
    return await _weekly_choice_sync(game_loop, game_id, session, weekly, source_branch)
