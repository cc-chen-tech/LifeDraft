"""Summary and ending endpoints.

This module provides endpoints for:
- GET /{game_id}/state: Get current game state
- POST /{game_id}/summary: Generate game summary
- GET /{game_id}/ending: Evaluate and return game ending
- DELETE /{game_id}/session-debug: Debug endpoint for session testing
"""

import asyncio
import logging
from typing import Annotated, Any, Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from src.ai.narrative.style_manifest import get_style
from src.api.deps import (
    get_current_user_optional,
    get_db,
    requested_story_branch,
    require_session as _require_session,
)  # noqa: N813
from src.api.schemas import (
    GameStateResponse,
    GenerateSummaryRequest,
    LifeSummaryProgress,
    LifeSummaryResult,
)
from src.api.services.ending_review import EndingReview
from src.api.services.life_summary_source import LifeSummarySource, discard_stale_session
from src.api.services.save_point_preview import resume_committed_session
from src.api.services.session_service import discard_rewound_session
from src.api.session_store import GameLoopSession, session_store
from src.game.daily_chapter_length import daily_chapter_length
from src.game.endings import EndingEvaluator
from src.game.game_loop import GameLoop
from src.services.life_summary import LifeSummaryJob, fingerprint
from src.services.life_summary_grounding import build_grounded_fallback
from src.services.life_summary_parts import Evidence, split_history

logger = logging.getLogger(__name__)
router = APIRouter()


# Debug endpoint: for testing session expiry scenarios
@router.delete("/{game_id}/session-debug")
async def clear_session_for_debug(
    game_id: int,
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> dict[str, str]:
    """Debug: Clear session for specified game, simulating session expiry."""
    await session_store.clear_current(game_id, user_id)
    logger.debug(f"Cleared session for game_id={game_id}, user_id={user_id}")
    return {"message": f"Session cleared for game {game_id}"}


@router.get("/{game_id}/state", response_model=GameStateResponse)
async def get_game_state(
    game_id: int,
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> GameStateResponse:
    """Get current game state, progress, and round info."""
    await resume_committed_session(session_store.get(game_id, user_id))
    session = _require_session(game_id, user_id)
    game_loop = session.game_loop

    player_state = game_loop.player_state.to_dict() if game_loop.player_state else {}
    player_state.pop("four_week_rejections", None)
    from src.game.weekly_records import story_view

    player_state = story_view(player_state)

    # Build progress info
    progress = {
        "age": player_state.get("age", 0),
        "week": player_state.get("week", 0),
        "year": player_state.get("year", 0),
    }

    # Build round info
    # current_round lives on player_state, not game_loop directly
    round_info = {
        "current_round": player_state.get("current_round", 0),
        "game_over": game_loop.is_game_over(),
    }

    # Get current event if exists
    # ★ 关键修复：不再主动从 round_history 恢复故事
    # 原因：前端在 result 阶段已经有完整故事（原故事+续写），不应该被旧故事覆盖
    # 故事恢复应该只在特定场景下进行（如页面刷新后重新加载）
    current_event: Optional[dict[str, Any]] = None
    logger.info(
        f"[GetGameState] game_loop.current_event exists: {game_loop.current_event is not None}"
    )
    if game_loop.current_event:
        current_event = (
            game_loop.current_event.model_dump()
            if not isinstance(game_loop.current_event, dict)
            else game_loop.current_event
        )
        logger.info(
            f"[GetGameState] Returning current_event with options count: {len(current_event.get('options', []))}"
        )
    else:
        logger.info("[GetGameState] No current_event, returning None")

    _raw_quality_level = getattr(game_loop, "quality_level", None)
    constraint_level = _raw_quality_level if isinstance(_raw_quality_level, str) else "expert"

    # Include narrative style in player_state for frontend access
    _raw_style_id = getattr(game_loop, "narrative_style_id", None)
    narrative_style_id = _raw_style_id if isinstance(_raw_style_id, str) else None
    if narrative_style_id:
        player_state["narrative_style_id"] = narrative_style_id

    # Get narrative style name
    narrative_style_name = None
    if narrative_style_id:
        style = get_style(narrative_style_id)
        if style:
            narrative_style_name = style.style_name

    return GameStateResponse(
        game_id=game_id,
        player_state=player_state,
        progress=progress,
        round_info=round_info,
        current_event=current_event,
        timeline=player_state.get("timeline"),
        constraint_level=constraint_level,
        daily_chapter_length=daily_chapter_length(player_state, game_loop.language),
        narrative_style_id=narrative_style_id,
        narrative_style_name=narrative_style_name,
    )


def _language(session: GameLoopSession) -> str:
    return "en" if getattr(session, "language", None) == "en" else "zh"


async def _require_review_branch(
    session: GameLoopSession, loop: GameLoop, requested: Optional[str], detail: str,
) -> None:
    if requested is not None and (
        loop.player_state is None or (loop.player_state.save_branch or "original") != requested
    ):
        # Either the tab or this worker could predate the rewind. Evict only
        # a worker that still disagrees with the database, never a preview.
        if session.preview is None:
            await asyncio.to_thread(discard_rewound_session, session, loop)
        raise HTTPException(status_code=409, detail=detail)


def _verified_signature(
    source: LifeSummarySource, language: str, session: GameLoopSession, loop: GameLoop,
    job: Optional[LifeSummaryJob] = None,
) -> str:
    signature = fingerprint((language, source.branch, source.history))
    if job is not None and (session.life_summary is not job or signature != job.signature):
        raise HTTPException(status_code=409, detail="stale_life_summary")
    try:
        if not source.saved(fresh=True):
            discard_stale_session(session, loop, source.matches)
            raise HTTPException(status_code=409, detail="stale_life_summary")
    except (SQLAlchemyError, ValueError, TypeError, OverflowError) as exc:
        logger.warning("Cannot check saved summary source (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="life_summary_unavailable") from None
    return signature


def _progress(job: LifeSummaryJob) -> JSONResponse:
    return JSONResponse(
        job.progress(),
        status_code=200 if job.status == "failed" else 202,
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/{game_id}/summary",
    response_model=LifeSummaryResult,
    response_model_exclude_none=True,
    responses={202: {"model": LifeSummaryProgress}},
)
async def generate_summary(
    game_id: int,
    req: GenerateSummaryRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
    prefer: Annotated[Optional[str], Header()] = None,
    source_branch: Annotated[Optional[str], Depends(requested_story_branch)] = None,
) -> Union[JSONResponse, dict[str, Any]]:
    """Start only on explicit request. Older clients can still await one response."""
    session = _require_session(game_id, user_id)
    game_loop = session.game_loop
    await _require_review_branch(session, game_loop, source_branch, "stale_life_summary")
    player = game_loop.player_state
    language = _language(session)
    source = LifeSummarySource.capture(game_id, user_id, req.weeks, player)
    history = source.history

    def prepare() -> tuple[str, list[Evidence]]:
        return _verified_signature(source, language, session, game_loop), split_history(history)

    def attached() -> bool:
        return (
            session.game_loop is game_loop
            and _language(session) == language
            and getattr(session, "retired", False) is not True
            and source.matches(game_loop.player_state)
        )

    signature, parts = await asyncio.to_thread(prepare)
    if not attached():
        raise HTTPException(status_code=409, detail="stale_life_summary")
    if not history:
        return {
            "start_week": 1,
            "end_week": (player.week + 1) if player else 1,
            "summary_text": (
                "Your story has just begun. There are no completed chapters to summarize yet."
                if language == "en" else "你的人生故事刚刚开始，还没有足够的经历可以总结。"
            ),
        }

    asynchronous = prefer == "respond-async"

    # No await between checking and installing a job. Concurrent identical
    # requests in this session observe a single in-flight generation.
    job = getattr(session, "life_summary", None)
    if (
        not isinstance(job, LifeSummaryJob)
        or job.signature != signature
        or job.weeks != req.weeks
        or job.status == "failed"
        or job.fallback
    ):
        # Failed synchronous and anonymous requests may have no durable cache.
        previous = (
            job.checkpoints
            if isinstance(job, LifeSummaryJob) and job.signature == signature
            else {}
        )
        job = LifeSummaryJob(
            game_id, user_id, req.weeks, signature, len(parts), checkpoints=previous.copy()
        )
        session.life_summary = job

        def current() -> bool:
            return session.life_summary is job and attached() and source.saved()

        job.task = asyncio.create_task(
            job.run(
                game_loop.ai_generator, history, parts, current,
                legacy=not asynchronous, language=language,
            )
        )
    if asynchronous:
        return _progress(job)
    if job.task:
        try:
            await asyncio.wait_for(asyncio.shield(job.task), timeout=27)
        except asyncio.TimeoutError:
            # Keep the same task available for the next request without waiting
            # beyond the original browser's 30-second request deadline.
            raise HTTPException(status_code=409, detail="life_summary_still_running") from None
    await asyncio.to_thread(_verified_signature, source, language, session, game_loop, job)
    if session.life_summary is not job or not attached():
        raise HTTPException(status_code=409, detail="stale_life_summary")
    if job.result is None:
        raise HTTPException(status_code=503, detail="life_summary_incomplete")
    return job.result


@router.get(
    "/{game_id}/summary/{job_id}",
    response_model=Union[LifeSummaryResult, LifeSummaryProgress],
    response_model_exclude_none=True,
    responses={202: {"model": LifeSummaryProgress}},
)
async def life_summary_progress(
    game_id: int,
    job_id: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> JSONResponse:
    """Polling never restores a session or starts another generation."""
    session = session_store.get(game_id, user_id)
    job = session.life_summary if session else None
    if session is None or job is None or job.job_id != job_id:
        raise HTTPException(status_code=404, detail="life_summary_not_found")
    if job.fallback:
        raise HTTPException(status_code=503, detail="life_summary_incomplete")
    if job.result is None and job.status != "failed":
        return _progress(job)
    loop = session.game_loop
    source = LifeSummarySource.capture(game_id, user_id, job.weeks, loop.player_state)
    language = _language(session)
    await asyncio.to_thread(_verified_signature, source, language, session, loop, job)
    if (
        session.retired
        or session.life_summary is not job
        or session.game_loop is not loop
        or _language(session) != language
        or not source.matches(loop.player_state)
    ):
        raise HTTPException(status_code=409, detail="stale_life_summary")
    if job.result is None:
        return _progress(job)
    return JSONResponse(job.result, headers={"Cache-Control": "no-store"})


def _generate_fallback_summary(story_history: list[dict[str, Any]], player: Any) -> str:
    """Generate fallback summary when AI call fails."""
    if not story_history:
        return "您的人生故事刚刚开始。"
    _ = player
    weeks = [item.get("week", 0) for item in story_history]
    return build_grounded_fallback(story_history, min(weeks) + 1, max(weeks) + 1)


@router.get("/{game_id}/ending", responses={202: {"model": LifeSummaryProgress}})
async def get_ending(
    game_id: int,
    user_id: Optional[int] = Depends(get_current_user_optional),
    prefer: Annotated[Optional[str], Header()] = None,
    job_id: Optional[str] = None,
    source_branch: Annotated[Optional[str], Depends(requested_story_branch)] = None,
) -> JSONResponse:
    """Only the initial request may start work or restore a game session."""
    session = session_store.get(game_id, user_id) if job_id is not None else _require_session(game_id, user_id)
    job = session.ending_review if session else None
    if session is None or (job_id is not None and (job is None or job.job_id != job_id)):
        raise HTTPException(status_code=404, detail="ending_not_found")
    loop = session.game_loop
    await _require_review_branch(session, loop, source_branch, "stale_ending")
    if not loop.is_game_over():
        raise HTTPException(status_code=400, detail="Game is not over yet")

    if isinstance(job, EndingReview) and job.result:
        saved = await asyncio.to_thread(job.saved_result, session, loop, get_db(), job_id is not None)
        if saved is not None:
            return JSONResponse(saved, headers={"Cache-Control": "no-store"})
        if job_id is not None or session.retired or session.game_loop is not loop:
            raise HTTPException(status_code=409, detail="stale_ending")
        job = None if session.ending_review is job else session.ending_review
    if not isinstance(job, EndingReview) or (job_id is None and job.status == "failed"):
        # An anonymous session has no database memo. Preserve its valid work
        # until the new snapshot and each individual input have been verified.
        previous = job if isinstance(job, EndingReview) else None
        job = EndingReview(
            game_id, user_id, None, previous.signature if previous else "", 1,
            checkpoints=previous.checkpoints.copy() if previous else {},
        )
        session.ending_review = job
        job.task = asyncio.create_task(job.generate(
            session, loop, get_db(), EndingEvaluator(ai_generator=loop.ai_generator),
        ))
    if job.task and not job.task.done() and job.status != "failed":
        if prefer == "respond-async" or job_id is not None:
            return _progress(job)
        await asyncio.shield(job.task)
    if session.game_loop is not loop or session.retired is True:
        raise HTTPException(status_code=409, detail="stale_ending")
    if job.result is None:
        if job.error_status == 409:
            await asyncio.to_thread(job.discard_if_stale, session, loop)
        raise HTTPException(
            status_code=job.error_status,
            detail="stale_ending" if job.error_status == 409 else "incomplete_ending",
        )
    return JSONResponse(job.result, headers={"Cache-Control": "no-store"})
