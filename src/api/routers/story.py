"""Story adjustment router — rewrite segment, regenerate full story, assistant chat."""

import asyncio
import logging
import os
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.ai.professional_risk import guard_display_claims
from src.api.deps import (
    branch_replay_only,
    get_current_user_optional,
    require_session as _require_session,
    requested_story_source,
    story_action_loop,
)  # noqa: N813
from src.api.routers.gameplay.sse_helpers import (
    get_or_start_regeneration,
    require_retained_story,
    wait_for_event_generation,
    prepare_story_edit,
    rewrite_error,
    stream_regenerate,
    stream_rewrite,
)
from src.api.schemas import (
    RegenerateStoryRequest,
    RewriteStoryRequest,
    StoryChatRequest,
    StoryChatResponse,
)
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.chapter_access import quota_error, require_generation_credit
from src.services.membership import QuotaExhausted
from src.api.services.generation_snapshot import require_current_event
from src.api.services.regeneration_receipts import regeneration_digest
from src.api.services.session_service import discard_rewound_session, story_delivery
from src.api.session_store import GameLoopSession
from src.game.game_loop import GameLoop
from src.game.assistant_grounding import AssistantGroundingService
from src.observability.request_context import provided_operation_id
from src.observability.story_delivery import SubscriberWait, operation_source

logger = logging.getLogger(__name__)
router = APIRouter()


def _is_api_contract_probe(request: Request) -> bool:
    """Detect Playwright APIRequest endpoint probes used by the E2E contract gate."""
    if os.getenv("E2E_CONTRACT_PROBE_FAST") != "1":
        return False
    return request.headers.get("x-e2e-contract-probe") == "1"


def _regeneration_digest(request: Request, game_id: int, user_id: Optional[int]) -> Optional[str]:
    values = request.headers.getlist("X-Operation-ID")
    if not values:
        return None
    operation_id = provided_operation_id(values[0])
    if len(values) != 1 or operation_id is None:
        raise HTTPException(status_code=400, detail="Invalid X-Operation-ID")
    return regeneration_digest(operation_id, game_id, user_id)


def _rewrite_fields(
    req: RewriteStoryRequest, session: GameLoopSession, request: Request, loop: GameLoop,
) -> dict[str, Any]:
    fields = req.model_dump()
    fields["replay_only"] = branch_replay_only(request, loop)
    if "language" not in req.model_fields_set and session.language in ("en", "zh"):
        fields["language"] = session.language
    return fields


@router.post("/{game_id}/rewrite")
async def rewrite_story(
    game_id: int,
    req: RewriteStoryRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Rewrite only the requested part of the current story."""
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request, identified_edit=bool(req.request_id))
    wait, pending = prepare_story_edit(
        game_loop, game_id, transport="sync", session=session,
        **_rewrite_fields(req, session, request, game_loop),
    )
    source = "unresolved"
    try:
        async with story_delivery(session, game_loop, source_branch):
            result, source = await pending
        wait.finish(source)
        return result
    except Exception as exc:
        wait.finish(source, "failed")
        status, message = rewrite_error(exc)
        raise HTTPException(status_code=status, detail=message) from exc


@router.post("/{game_id}/regenerate")
async def regenerate_story(
    game_id: int,
    req: RegenerateStoryRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Regenerate the entire current story and generate new options (non-streaming).

    ★ 现在使用完整的 generate_round_event 流程，
    确保一致性校验、关系事件、世界模型等都正常工作。
    """
    if _is_api_contract_probe(request):
        raise HTTPException(
            status_code=422,
            detail="API contract probe should not trigger story regeneration",
        )

    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, regeneration_source=source_digest or "")
    game_loop = session.game_loop
    await require_generation_credit(user_id, game_loop)
    branch = getattr(game_loop.player_state, "save_branch", None) or "original"

    wait = SubscriberWait(game_loop, "sync", "regeneration")
    source = "unresolved"
    try:
        digest = _regeneration_digest(request, game_id, user_id)
        operation, started = get_or_start_regeneration(
            game_loop, game_id, session, regeneration_digest=digest, source_digest=source_digest
        )
        source = operation_source(operation, started)
        snapshot = await wait_for_event_generation(operation)
        if snapshot.replayed:
            source = "replayed"
        async with story_delivery(session, game_loop, branch):
            if snapshot.status == "failed" or snapshot.result is None:
                failure = snapshot.failure or {}
                if failure.get("code") == QuotaExhausted.code:
                    raise quota_error()
                status = 409 if failure.get("code") == "STALE_EVENT_REVISION" else 500
                if failure.get("retained_current"):
                    await require_retained_story(game_loop, game_id, session, operation.key)
                    status = 503
                raise HTTPException(
                    status_code=status,
                    detail=snapshot.error or "Story regeneration failed",
                )
            await asyncio.to_thread(
                require_current_event, game_loop, game_id, session, snapshot.result,
                regeneration_digest=digest,
            )
        wait.finish(source)
        return {
            "new_story": snapshot.result.event_description,
            "event": snapshot.result.model_dump(),
        }
    except EventGenerationConflict as exc:
        await asyncio.to_thread(discard_rewound_session, session, game_loop)
        wait.finish(source, "failed")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HTTPException:
        wait.finish(source, "failed")
        raise
    except asyncio.TimeoutError as exc:
        wait.finish(source, "timeout")
        raise HTTPException(status_code=504, detail="Story regeneration is still running") from exc


@router.post("/{game_id}/rewrite-stream")
async def rewrite_story_stream(
    game_id: int,
    req: RewriteStoryRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Send progress and one complete, durably saved edit over SSE."""
    session = _require_session(game_id, user_id, story_request=request)
    game_loop, source_branch = story_action_loop(session, request, identified_edit=bool(req.request_id))
    return StreamingResponse(
        stream_rewrite(
            game_loop, game_id, session=session, source_branch=source_branch, **_rewrite_fields(req, session, request, game_loop)
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{game_id}/regenerate-stream")
async def regenerate_story_stream(
    game_id: int,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Regenerate the entire current story via SSE streaming.

    ★ 现在使用完整的 generate_round_event 流程，
    确保一致性校验、关系事件、世界模型等都正常工作。

    Yields:
        - status: regeneration progress
        - story: streamed story chunks
        - complete: final event with options
    """
    if _is_api_contract_probe(request):
        raise HTTPException(
            status_code=422,
            detail="API contract probe should not trigger story regeneration",
        )

    source_digest = requested_story_source(request)
    session = _require_session(game_id, user_id, regeneration_source=source_digest or "")
    game_loop = session.game_loop
    await require_generation_credit(user_id, game_loop)

    # Parse Last-Event-ID for reconnection support
    last_event_id_str = request.headers.get("Last-Event-ID")
    try:
        last_event_id = int(last_event_id_str) if last_event_id_str is not None else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Last-Event-ID") from exc

    return StreamingResponse(
        stream_regenerate(
            game_loop, game_id, session, last_event_id,
            regeneration_digest=_regeneration_digest(request, game_id, user_id),
            source_digest=source_digest,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{game_id}/chat", response_model=StoryChatResponse)
async def story_assistant_chat(
    game_id: int,
    req: StoryChatRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Ask the story assistant a question about the game world, characters, etc."""
    session = _require_session(game_id, user_id)
    game_loop = session.game_loop

    try:
        if game_loop.player_state is None:
            raise HTTPException(status_code=409, detail="Game state is unavailable")
        answer = AssistantGroundingService(game_loop.ai_generator).answer(
            req.message,
            game_loop.player_state,
            language=req.language,
        )
        reply = guard_display_claims(answer.reply, language=req.language)
        if reply is None:
            reply = AssistantGroundingService._fallback(req.language).reply
        return StoryChatResponse(reply=reply)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Story chat failed")
        raise HTTPException(status_code=500, detail="Story chat failed") from e
