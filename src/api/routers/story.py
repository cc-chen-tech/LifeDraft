"""Story adjustment router — rewrite segment, regenerate full story, assistant chat."""

import asyncio
import logging
import os
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.ai.professional_risk import apply_professional_risk_guardrail
from src.api.deps import (
    get_current_user_optional,
    get_db,
    require_session as _require_session,
)  # noqa: N813
from src.api.routers.gameplay.sse_helpers import (
    _enqueue_accepted_daily_projection,
    invalidate_daily_media_after_event_replacement,
    rewrite_current_story,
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
from src.api.session_store import GameLoopSession
from src.game.assistant_grounding import AssistantGroundingService

logger = logging.getLogger(__name__)
router = APIRouter()


def _is_api_contract_probe(request: Request) -> bool:
    """Detect Playwright APIRequest endpoint probes used by the E2E contract gate."""
    if os.getenv("E2E_CONTRACT_PROBE_FAST") != "1":
        return False
    return request.headers.get("x-e2e-contract-probe") == "1"


def _rewrite_fields(req: RewriteStoryRequest, session: GameLoopSession) -> dict[str, Any]:
    fields = req.model_dump()
    if "language" not in req.model_fields_set and session.language in ("en", "zh"):
        fields["language"] = session.language
    return fields


@router.post("/{game_id}/rewrite")
async def rewrite_story(
    game_id: int,
    req: RewriteStoryRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Rewrite only the requested part of the current story."""
    session = _require_session(game_id, user_id)
    try:
        return await asyncio.to_thread(
            rewrite_current_story, session.game_loop, game_id, session=session, **_rewrite_fields(req, session)
        )
    except Exception as exc:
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

    session = _require_session(game_id, user_id)
    game_loop = session.game_loop

    # The daily backend resolves this request defensively: a complete current
    # event is replaced atomically; a missing/incomplete event is generated.

    try:
        from src.game.daily_event_revision import regenerate_daily_event_atomically
        from src.game.daily_timeline import is_daily_timeline

        if is_daily_timeline(game_loop.player_state):
            db = get_db()
            # P2-性能修复：同步生成+持久化移出事件循环。
            new_event = await asyncio.to_thread(
                regenerate_daily_event_atomically,
                game_loop,
                persist_callback=lambda candidate: db.save_game_progress(
                    game_id, candidate
                ),
            )
            invalidate_daily_media_after_event_replacement(game_loop, game_id)
            _enqueue_accepted_daily_projection(
                game_id, new_event, game_loop.player_state, replacement=True
            )
            return {
                "new_story": new_event.event_description,
                "event": new_event.model_dump(),
            }
        # ★ 重置生成标志位，防止并发检查失败
        # （用户可能在之前生成未完成时点击重新生成）
        if hasattr(game_loop, "_event_generator_service"):
            game_loop._event_generator_service._generating = False
            game_loop._event_generator_service._generating_start_time = None

        # ★ 清空当前事件，让 generate_round_event 生成全新事件
        # 这确保使用完整流程：人物引入、历史摘要、关系事件、世界模型等
        game_loop.current_event = None
        if game_loop.player_state:
            game_loop.player_state.current_event_data = None

        # ★ 使用完整的 generate_round_event 流程（P2-性能修复：移出事件循环）
        new_event = await asyncio.to_thread(
            game_loop.generate_round_event,
            stream_callback=None,
            status_callback=None,
        )

        if not new_event:
            raise HTTPException(status_code=500, detail="Failed to generate new event")

        return {
            "new_story": new_event.event_description,
            "event": new_event.model_dump(),
        }
    except Exception as e:
        logger.error(f"Story regeneration failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{game_id}/rewrite-stream")
async def rewrite_story_stream(
    game_id: int,
    req: RewriteStoryRequest,
    request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Send progress and one complete, durably saved edit over SSE."""
    session = _require_session(game_id, user_id)
    return StreamingResponse(
        stream_rewrite(session.game_loop, game_id, session=session, **_rewrite_fields(req, session)),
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

    session = _require_session(game_id, user_id)
    game_loop = session.game_loop

    # Parse Last-Event-ID for reconnection support
    last_event_id_str = request.headers.get("Last-Event-ID")
    last_event_id = int(last_event_id_str) if last_event_id_str is not None else None

    # ★ 移除 current_event 检查，因为重新生成可以在任何状态下工作
    # 即使没有 current_event，也可以生成新事件

    # Clear cache before starting regeneration
    if last_event_id is None:
        session.clear_sse_cache()

    return StreamingResponse(
        stream_regenerate(game_loop, game_id, session, last_event_id),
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
        return StoryChatResponse(
            reply=apply_professional_risk_guardrail(answer.reply, language=req.language)
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Story chat failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
