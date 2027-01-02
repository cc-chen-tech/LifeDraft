"""Games router — CRUD for game sessions (create, list, load, save, delete).

Includes narrative-style endpoints for style browsing and per-game style updates.
"""

import asyncio
import logging
import sqlite3
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from threading import BoundedSemaphore
from time import monotonic
from typing import Annotated, Any, Dict, Iterator, List, Optional, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from config.feature_flags import get_feature
from src.ai.narrative.style_manifest import get_default_loader, get_style
from src.api.deps import get_current_user, get_current_user_optional, get_db
from src.api.schemas import CreateGameRequest  # 时间回溯存档系统
from src.api.schemas import (CreateSavePointRequest, GameListItem,
                             GameStateResponse, MessageResponse,
                             SaveGameResponse, SavePointItem,
                             SavePointListResponse, StateSnapshotItem,
                             StateTimelineResponse, UpdateCharacterSettingsRequest,
                             UpdateGameSettingsRequest,
                             ReplaceStoryOriginRequest,
                             ReplaceStoryOriginResponse)
from src.api.services.daily_worker_save import _mark_orphaned_generation_interrupted  # noqa: F401
from src.api.services.daily_worker_save import bind_daily_worker
from src.api.services.chapter_access import require_credit
from src.api.services.generation_snapshot import STALE, story_commit_owner
from src.api.services.save_point_preview import (
    confirm_preview, open_preview, resume_committed_session, save_current_snapshot,
)
from src.api.services.session_service import (
    bind_cold_session, require_confirmed_session, session_service,
)
from src.api.session_store import GameLoopSession, session_store
from src.database.models import Game, GameState, SessionLocal, StoryArchive
from src.database.state_repository import StaleGameState, StateRepository
from src.database.game_repository import game_chapter_length
from src.game.daily_chapter_length import DailyChapterLength, daily_chapter_length
from src.game.game_initializer import GameInitializer
from src.game.game_loop import GameLoop
from src.game.profile_name import renamed_profile
from src.game.state import PlayerState
from src.game.story_origin import (StoryOriginLocked,
                                   StoryOriginRevisionConflict,
                                   canonical_story_settings,
                                   rebase_draft_story_origin,
                                   refresh_draft_profile,
                                   refresh_draft_relationships)
from src.utils.legacy_data import strip_retired_wealth_keys
from src.utils.language import detect_language_from_state

logger = logging.getLogger(__name__)
router = APIRouter()
_chapter_length_slots = BoundedSemaphore(2)


def _format_utc_timestamp(value: Optional[datetime]) -> Optional[str]:
    """Serialize database UTC timestamps as unambiguous ISO 8601 values."""
    if value is None:
        return None
    utc_value = (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )
    return utc_value.isoformat().replace("+00:00", "Z")


def _deep_merge_dicts(existing: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    """Merge nested character settings without dropping unrelated existing fields."""
    current, patch = existing.get("traits"), updates.get("traits")
    if "traits" in existing and not isinstance(current, dict) and isinstance(patch, dict):
        # Older saves keep personality directly in traits. Promote that field
        # before merging interests, including an explicit clear. Missing traits
        # must still allow a legacy personality card to supply its description.
        previous = current if isinstance(current, (str, list)) else None
        existing = {**existing, "traits": {"personality": previous}}
    return _merge_nested_fields(existing, updates)


def _merge_nested_fields(existing: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(existing)
    for key, value in updates.items():
        current_value = merged.get(key)
        if isinstance(current_value, dict) and isinstance(value, dict):
            merged[key] = _merge_nested_fields(current_value, value)
        else:
            merged[key] = value
    return merged


def _is_before_first_played_round(state_data: Dict[str, Any]) -> bool:
    week = state_data.get("week", 0)
    current_round = state_data.get("current_round", 0)
    round_history = state_data.get("round_history") or []
    return int(week or 0) <= 0 and int(current_round or 0) <= 0 and not round_history


def _public_player_state(state: Any, game_loop: GameLoop) -> Dict[str, Any]:
    """Expose the active story language, keeping deduplication data server-side."""
    if state is None:
        return {}
    payload = dict(state.to_dict())
    payload.pop("last_story_rewrite", None)
    payload.pop("four_week_rejections", None)
    from src.game.weekly_records import story_view

    payload = story_view(payload)
    language = getattr(game_loop, "language", None)
    if language in ("zh", "en"):
        payload["language"] = language
    return payload


def _timeline_from_state(state: Any) -> Optional[Dict[str, Any]]:
    """Read timeline from serialized state without leaking mock/model sentinels."""
    if state is None:
        return None
    try:
        payload = state.to_dict()
    except (AttributeError, TypeError):
        return None
    timeline = payload.get("timeline") if isinstance(payload, dict) else None
    return timeline if isinstance(timeline, dict) else None


def _invalidate_daily_prefetch_for_saved_state(
    *, game_id: int, state_data: Dict[str, Any]
) -> None:
    """Fence a persisted current event when no live GameLoop is loaded."""

    current_event = state_data.get("current_event_data")
    if not isinstance(current_event, dict):
        return
    event_id = current_event.get("event_id")
    revision = current_event.get("revision")
    if not isinstance(event_id, str) or not event_id:
        return
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        return
    from src.services.daily_recommended_prefetch import (
        invalidate_daily_recommended_prefetch_for_event,
    )

    invalidate_daily_recommended_prefetch_for_event(
        game_id=game_id,
        event_id=event_id,
        revision=revision,
    )


@router.post("", response_model=GameStateResponse, status_code=201)
async def create_game(
    req: CreateGameRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """Create a new game from character settings."""
    await require_credit(user_id)
    db = get_db()
    try:
        # 将 constraint_level 注入 character_settings
        character_settings = dict(req.character_settings)
        character_settings["constraint_level"] = req.constraint_level

        initializer = GameInitializer(game_db=db, language=req.language)
        # P2-性能修复：初始化含 DB 写入与风格自动匹配（可能触发向量检索），
        # 移出事件循环执行。facade 每次调用自开 session，无跨线程复用问题。
        game_loop, game_id = await asyncio.to_thread(
            initializer.initialize_game_from_settings,
            character_settings=character_settings,
            player_name=req.player_name,
            life_vision=req.life_vision,
            user_id=user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Store in session
    session_store.put(game_id, game_loop, user_id=user_id, language=req.language)

    # ★ 服务端会话管理：记录活跃游戏
    if user_id:
        db.set_active_game(user_id, game_id)

    state = game_loop.get_state()
    return GameStateResponse(
        game_id=game_id,
        player_state=_public_player_state(state, game_loop),
        progress=game_loop.get_progress(),
        round_info=game_loop.get_round_info(),
        current_event=(game_loop.current_event.model_dump() if game_loop.current_event else None),
        daily_chapter_length=daily_chapter_length(state, game_loop.language),
        timeline=_timeline_from_state(state),
        constraint_level=req.constraint_level,
    )


def _response_from_live_session(game_id: int, game_loop) -> GameStateResponse:
    state = game_loop.get_state()
    quality_level = getattr(game_loop, "quality_level", "expert")
    return GameStateResponse(
        game_id=game_id,
        player_state=_public_player_state(state, game_loop),
        progress=game_loop.get_progress(),
        round_info=game_loop.get_round_info(),
        current_event=(game_loop.current_event.model_dump() if game_loop.current_event else None),
        daily_chapter_length=daily_chapter_length(state, game_loop.language),
        timeline=_timeline_from_state(state),
        constraint_level=quality_level if isinstance(quality_level, str) else "expert",
    )


@router.get("", response_model=List[GameListItem])
async def list_games(
    limit: int = 50,
    user_id: int = Depends(get_current_user),
):
    """List saved games for the current user."""
    db = get_db()
    games = db.list_saved_games(user_id, limit=limit)
    return [
        GameListItem(
            game_id=g["game_id"],
            player_name=g.get("player_name", ""),
            week=g.get("week", 0),
            age=g.get("age", 22),
            created_at=_format_utc_timestamp(g.get("created_at")),
            updated_at=_format_utc_timestamp(g.get("updated_at")),
            has_progress=g.get("has_progress", False),
        )
        for g in games
    ]


@router.get("/active", response_model=GameStateResponse)
async def get_active_game(
    request: Request,
    user_id: int = Depends(get_current_user),
):
    """
    ★ 获取用户当前活跃的游戏并自动恢复。

    用于iPad等设备上localStorage失效时的会话恢复。
    如果用户有活跃游戏，自动加载并返回游戏状态。
    如果没有活跃游戏，返回404。
    """
    # ★ 调试日志：检查认证信息
    cookie_token = request.cookies.get("auth_token")
    logger.info(f"[get_active_game] user_id={user_id}, has_auth_token={cookie_token is not None}")

    db = get_db()
    active_game_id = db.get_active_game(user_id)

    if not active_game_id:
        raise HTTPException(status_code=404, detail="No active game found")

    logger.info(f"[get_active_game] Found active game for user {user_id}: game_id={active_game_id}")

    live_session = await resume_committed_session(
        session_service.get(active_game_id, user_id), explicit_load=True,
    )
    if live_session is not None:
        logger.info("[get_active_game] Reusing live session for exact phase recovery")
        return _response_from_live_session(active_game_id, live_session.game_loop)

    # 加载游戏状态
    state_data = db.load_saved_game(active_game_id, user_id)
    if state_data is None:
        # 游戏已被删除，清除活跃引用
        db.clear_active_game(user_id, expected_game_id=active_game_id)
        raise HTTPException(status_code=404, detail="Active game no longer exists")

    logger.info(f"[get_active_game] Loaded state_data for game_id={active_game_id}")

    # 确定语言
    language = detect_language_from_state(state_data)

    # 创建 GameLoop 并加载状态
    try:
        constraint_level = state_data.get("constraint_level", "expert") if state_data else "expert"
        game_loop = GameLoop(language=language, quality_level=constraint_level)
        bind_daily_worker(game_loop, active_game_id)
        game_loop.load_game(state_data, resume_workers=False)
        owner = bind_cold_session(active_game_id, user_id, game_loop, language, state_data)
        if owner.game_loop is not game_loop:
            return _response_from_live_session(active_game_id, owner.game_loop)
        logger.info("[get_active_game] GameLoop loaded successfully")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[get_active_game] Failed to load game")
        raise HTTPException(status_code=500, detail="Failed to load game state") from e

    try:
        state = game_loop.get_state()
        player_state_dict = _public_player_state(state, game_loop)
        logger.info("[get_active_game] State converted to dict successfully")
    except Exception as e:
        logger.exception("[get_active_game] Failed to convert state to dict")
        raise HTTPException(status_code=500, detail="Failed to serialize game state") from e

    return GameStateResponse(
        game_id=active_game_id,
        player_state=player_state_dict,
        progress=game_loop.get_progress(),
        round_info=game_loop.get_round_info(),
        current_event=(game_loop.current_event.model_dump() if game_loop.current_event else None),
        daily_chapter_length=daily_chapter_length(state, game_loop.language),
        timeline=_timeline_from_state(game_loop.player_state),
        constraint_level=constraint_level,
    )


async def _activate_loaded_game(game_id: int, user_id: int, owner: GameLoopSession) -> GameStateResponse:
    # Build from this loop before taking its commit lock. A later handover
    # cannot turn a successful activation into a conflict or change its body.
    loop = owner.game_loop
    response = _response_from_live_session(game_id, loop)
    try:
        active = get_db().set_active_game(
            user_id, game_id, commit_guard=story_commit_owner(loop, owner, game_id)
        )
    except StaleGameState as exc:
        raise HTTPException(status_code=409, detail=STALE) from exc
    if not active:
        await asyncio.to_thread(session_store.remove_if_current, owner, loop)
        raise HTTPException(status_code=404, detail="Game not found or not owned by user")
    if getattr(loop.get_state(), "prior_narrative", None):
        from src.services.story_import.jobs import enqueue_artwork

        await asyncio.to_thread(enqueue_artwork, game_id, user_id, loop.get_state())
    return response


class PriorChapter(BaseModel):
    title: str
    event_description: str
    summary: str
    week: int
    round: int


@router.get("/{game_id}/prior-chapters")
def prior_chapters(game_id: int, user_id: int = Depends(get_current_user)) -> list[PriorChapter]:
    from src.services.story_import.archive import readable_chapters

    with SessionLocal() as db:
        archive = db.query(StoryArchive).join(Game).filter(
            Game.game_id == game_id, Game.user_id == user_id,
        ).one_or_none()
        if not archive:
            raise HTTPException(404, "没有找到该故事的历史章节。")
        return [PriorChapter.model_validate(entry) for entry in readable_chapters(archive)]


@router.get("/{game_id}/choice-snapshot", response_model=GameStateResponse)
async def read_saved_choice(
    game_id: int,
    user_id: int = Depends(get_current_user),
) -> GameStateResponse:
    """Read a durable choice receipt without replacing a live or preview session."""
    saved = await asyncio.to_thread(get_db().load_saved_game, game_id, user_id)
    if not saved:
        raise HTTPException(status_code=404, detail="Game not found or not owned by user")
    loop = GameLoop(
        language=detect_language_from_state(saved), quality_level=saved.get("constraint_level", "expert"),
    )
    try:
        loop.load_game(saved, resume_workers=False)
        return _response_from_live_session(game_id, loop)
    finally:
        loop.shutdown()


@router.get("/{game_id}", response_model=GameStateResponse)
async def load_game(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """Load a saved game and create a GameLoop session."""
    db = get_db()
    live_session = await resume_committed_session(
        session_service.get(game_id, user_id), explicit_load=True,
    )
    if live_session is not None:
        logger.info("[load_game] Reusing live session for exact phase recovery")
        return await _activate_loaded_game(game_id, user_id, live_session)

    state_data = db.load_saved_game(game_id, user_id)
    if state_data is None:
        raise HTTPException(status_code=404, detail="Game not found or not owned by user")

    # Determine language from state
    language = detect_language_from_state(state_data)

    # Create GameLoop and load state
    constraint_level = state_data.get("constraint_level", "expert") if state_data else "expert"
    game_loop = GameLoop(language=language, quality_level=constraint_level)
    bind_daily_worker(game_loop, game_id)
    game_loop.load_game(state_data, resume_workers=False)
    owner = bind_cold_session(game_id, user_id, game_loop, language, state_data)

    return await _activate_loaded_game(game_id, user_id, owner)


@router.post("/{game_id}/save", response_model=SaveGameResponse)
async def save_game(
    game_id: int,
    user_id: int = Depends(get_current_user),
    if_match: Annotated[Optional[str], Header(alias="If-Match", include_in_schema=False)] = None,
) -> SaveGameResponse:
    """Save only the currently committed game."""
    if if_match is not None:
        raise HTTPException(status_code=409, detail="use_confirm_save_point")
    session = session_service.get_or_restore(game_id, user_id)
    if not await asyncio.to_thread(save_current_snapshot, get_db(), session, game_id, user_id):
        raise HTTPException(status_code=503, detail="Failed to save game")
    return SaveGameResponse(success=True, message="Game saved")


@router.post("/{game_id}/confirm-save-point", response_model=SaveGameResponse)
async def confirm_save_point(
    game_id: int,
    if_match: Annotated[str, Header(alias="If-Match")],
    user_id: int = Depends(get_current_user),
) -> SaveGameResponse:
    """Confirm an owned preview once. Older servers must fail closed on this URL."""
    if not get_feature("save_point_confirmation"):
        raise HTTPException(status_code=409, detail="save_point_confirmation_disabled")
    if not await asyncio.to_thread(confirm_preview, get_db(), game_id, user_id, if_match):
        raise HTTPException(status_code=503, detail="Failed to confirm save point")
    return SaveGameResponse(success=True, message="Save point confirmed")


@router.delete("/{game_id}", response_model=MessageResponse)
async def delete_game(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """Delete a saved game."""
    db = get_db()

    # The repository clears the matching active pointer in the delete transaction.
    success = db.delete_saved_game(game_id, user_id)
    if not success:
        raise HTTPException(status_code=404, detail="Game not found or not owned by user")

    # Also remove from session store
    session_store.remove(game_id, user_id)

    return MessageResponse(message="Game deleted")


@router.post("/{game_id}/clear-cache", response_model=MessageResponse)
async def clear_game_cache(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """Clear session cache for a game (useful after database restoration)."""
    # Remove from session store to force reload from database
    removed = await session_store.clear_current(game_id, user_id)

    if removed:
        logger.info(f"Cleared session cache for game {game_id}, user {user_id}")
        return MessageResponse(message="Session cache cleared")
    else:
        return MessageResponse(message="No active session found for this game")


# ==================== 时间回溯存档系统 ====================


@router.post("/{game_id}/save-point", response_model=SaveGameResponse)
async def create_save_point(
    game_id: int,
    req: Optional[CreateSavePointRequest] = None,
    user_id: int = Depends(get_current_user),
) -> SaveGameResponse:
    """
    ★ 创建存档点（手动存档）。

    与自动保存不同，存档点会被持久化展示，用户可以随时回溯到这个时间点。
    """
    session = session_service.get_or_restore(game_id, user_id)

    state_id = await asyncio.to_thread(
        save_current_snapshot, get_db(), session, game_id, user_id,
        manual=True, save_name=req.save_name if req else None,
    )

    if state_id:
        return SaveGameResponse(
            success=True,
            message=f"存档点已创建 (ID: {state_id})",
        )
    else:
        raise HTTPException(status_code=500, detail="Failed to create save point")


@router.get("/{game_id}/save-points", response_model=SavePointListResponse)
async def list_save_points(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """
    ★ 列出游戏的所有存档点。
    """
    db = get_db()
    save_points = db.list_save_points(game_id, user_id)

    # 获取玩家名称
    player_name = "未命名"
    if save_points:
        player_name = save_points[0].get("player_name", "未命名")

    return SavePointListResponse(
        game_id=game_id,
        player_name=player_name,
        save_points=[
            SavePointItem(
                state_id=sp["state_id"],
                game_id=sp["game_id"],
                week=sp["week"],
                age=sp["age"],
                save_name=sp.get("save_name"),
                created_at=(sp["created_at"].isoformat() if sp.get("created_at") else None),
                player_name=sp.get("player_name", "未命名"),
            )
            for sp in save_points
        ],
        total=len(save_points),
    )


@router.get("/{game_id}/timeline", response_model=StateTimelineResponse)
async def get_state_timeline(
    game_id: int,
    limit: int = 50,
    user_id: int = Depends(get_current_user),
):
    """
    ★ 获取游戏状态时间线（包括自动快照和手动存档）。

    用于展示完整的时间回溯历史。
    """
    db = get_db()
    snapshots = db.get_all_states_for_game(game_id, user_id, limit=limit)

    # 获取玩家名称
    player_name = "未命名"
    if snapshots:
        player_name = snapshots[0].get("player_name", "未命名")

    return StateTimelineResponse(
        game_id=game_id,
        player_name=player_name,
        snapshots=[
            StateSnapshotItem(
                state_id=s["state_id"],
                game_id=s["game_id"],
                week=s["week"],
                age=s["age"],
                is_save_point=s["is_save_point"],
                save_name=s.get("save_name"),
                created_at=s["created_at"].isoformat() if s.get("created_at") else None,
                player_name=s.get("player_name", "未命名"),
            )
            for s in snapshots
        ],
        total=len(snapshots),
    )


@router.get(
    "/load-save-point/{state_id}",
    response_model=GameStateResponse,
    responses={200: {"headers": {"ETag": {
        "description": "Single-use preview token for the corresponding save request.",
        "schema": {"type": "string"},
    }}}},
)
async def load_save_point(
    state_id: int,
    user_id: int = Depends(get_current_user),
    response: Response = None,  # type: ignore[assignment]
) -> GameStateResponse:
    """Preview an owned snapshot. Send its ETag as If-Match to POST /{game_id}/confirm-save-point."""
    session = await asyncio.to_thread(open_preview, state_id, user_id)
    if response is not None and session.preview is not None:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["ETag"] = session.preview.etag
    return _response_from_live_session(session.game_id, session.game_loop)


@router.patch("/{game_id}/character-settings", response_model=MessageResponse)
async def update_character_settings(
    game_id: int,
    req: UpdateCharacterSettingsRequest,
    user_id: int = Depends(get_current_user),
):
    """
    Persist late character creation settings for an existing game.

    The create flow may add generated family, relationship, and trait
    settings after the initial game record exists. This endpoint preserves the
    manually selected settings and merges the generated settings into the saved
    player state before opening story generation starts.
    """
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock
    from src.services.daily_recommended_prefetch import (
        refresh_daily_recommended_prefetch_for_current_event,
    )

    with _get_game_state_lock(game_id):
        game_session = session_store.get(game_id, user_id=user_id)
        require_confirmed_session(game_session)
        db = get_db()
        source = db.load_profile_source(game_id, user_id)
        if source is None:
            raise HTTPException(
                status_code=404, detail="Game not found or not owned by user"
            )

        state_data, version = source
        existing_settings = state_data.get("character_settings") or {}
        if not isinstance(existing_settings, dict):
            existing_settings = {}
        incoming_settings = dict(req.character_settings)
        if isinstance(existing_settings.get("story_origin"), dict):
            canonical_settings = canonical_story_settings(existing_settings)
            for key in ("story_origin", "start_date", "era", "age"):
                if key in incoming_settings and incoming_settings[key] != canonical_settings.get(key):
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "story_origin_update_required"},
                    )
                incoming_settings.pop(key, None)
            merged_settings = canonical_story_settings(
                _deep_merge_dicts(canonical_settings, incoming_settings)
            )
        else:
            merged_settings = _deep_merge_dicts(existing_settings, incoming_settings)
        merged_settings = strip_retired_wealth_keys(merged_settings)

        updated_state = dict(state_data)
        if req.player_name is not None and req.player_name.strip():
            updated_state["player_name"] = req.player_name.strip()
            merged_settings = renamed_profile(
                merged_settings, state_data.get("player_name"), updated_state["player_name"],
            )
        updated_state["character_settings"] = merged_settings
        if req.life_vision is not None:
            updated_state["life_vision"] = req.life_vision
        profile_refreshed = refresh_draft_profile(state_data, updated_state)
        roster_refreshed = refresh_draft_relationships(state_data, updated_state)
        player_state = PlayerState.from_dict(updated_state)

        try:
            saved = db.save_game_progress(game_id, player_state, expected_profile=version)
        except StaleGameState as exc:
            raise HTTPException(409, detail={"code": "character_settings_conflict"}) from exc
        if not saved:
            raise HTTPException(status_code=500, detail="Failed to save character settings")

        settings_changed = (
            state_data.get("character_settings") != merged_settings
            or (
                req.player_name is not None
                and req.player_name.strip()
                and state_data.get("player_name") != req.player_name.strip()
            )
            or (
                req.life_vision is not None
                and state_data.get("life_vision") != req.life_vision
            )
        )
        if settings_changed and game_session and game_session.game_loop and game_session.game_loop.player_state:
            game_session.game_loop.player_state.character_settings = merged_settings
            if roster_refreshed:
                game_session.game_loop.player_state.relationships = player_state.relationships
                game_session.game_loop.player_state.characters = player_state.characters
                game_session.game_loop.player_state.draft_cast_members = player_state.draft_cast_members
            if profile_refreshed:
                game_session.game_loop.player_state.continuity_ledger = player_state.continuity_ledger
            if req.player_name is not None and req.player_name.strip():
                game_session.game_loop.player_state.player_name = req.player_name.strip()
            if req.life_vision is not None:
                game_session.game_loop.player_state.life_vision = req.life_vision
            refresh_daily_recommended_prefetch_for_current_event(
                game_id=game_id,
                user_id=user_id,
                game_loop=game_session.game_loop,
            )
        elif settings_changed:
            _invalidate_daily_prefetch_for_saved_state(
                game_id=game_id,
                state_data=state_data,
            )
    return MessageResponse(success=True, message="Character settings updated")


@router.patch("/{game_id}/story-origin", response_model=ReplaceStoryOriginResponse)
async def replace_story_origin(
    game_id: int,
    req: ReplaceStoryOriginRequest,
    user_id: int = Depends(get_current_user),
):
    """Atomically replace the complete origin of an unplayed owned draft."""
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    with _get_game_state_lock(game_id):
        game_session = session_store.get(game_id, user_id=user_id)
        require_confirmed_session(game_session)
        db = get_db()
        source = db.load_profile_source(game_id, user_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Game not found or not owned by user")

        state_data, version = source
        try:
            updated_state = rebase_draft_story_origin(
                state_data,
                req.story_origin.model_dump(),
                expected_revision=req.expected_revision,
            )
        except StoryOriginRevisionConflict:
            raise HTTPException(
                status_code=409,
                detail={"code": "story_origin_revision_conflict"},
            )
        except StoryOriginLocked:
            raise HTTPException(
                status_code=409,
                detail={"code": "story_origin_locked"},
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"code": str(exc)})

        player_state = PlayerState.from_dict(updated_state)
        try:
            saved = db.save_story_origin_progress(
                game_id, user_id, player_state,
                expected_revision=req.expected_revision, expected_profile=version,
            )
        except StoryOriginRevisionConflict:
            raise HTTPException(
                status_code=409,
                detail={"code": "story_origin_revision_conflict"},
            )
        except StoryOriginLocked:
            raise HTTPException(
                status_code=409,
                detail={"code": "story_origin_locked"},
            )
        if not saved:
            raise HTTPException(status_code=500, detail="Failed to save story origin")

        # Durability is the commit point. A live session sees the new revision
        # only after the complete state snapshot has been saved successfully.
        if game_session and game_session.game_loop:
            game_session.game_loop.load_game(player_state.to_dict())
            game_session.clear_options_cache()
            game_session.clear_sse_cache()

        origin = player_state.character_settings["story_origin"]
        timeline = player_state.timeline or {}
        return ReplaceStoryOriginResponse(
            success=True,
            story_origin=origin,
            timeline=timeline,
            character_settings=player_state.character_settings,
        )


def _set_chapter_length(game: Game, state: Optional[PlayerState], length: DailyChapterLength) -> bool:
    if daily_chapter_length(state, game.language) is None:
        raise HTTPException(status_code=422, detail="daily_chapter_length_unavailable")
    if game_chapter_length(game) == length:
        return False
    if game.initial_state is not None and not isinstance(game.initial_state, dict):
        raise HTTPException(status_code=409, detail="invalid_initial_state")
    # Replace only this top-level preference. Never rewrite the delivered chapter.
    initial = dict(game.initial_state or {})
    if length == "listen":
        initial["daily_chapter_length"] = "listen"
    else:
        initial.pop("daily_chapter_length", None)
    setattr(game, "initial_state", initial)
    return True


def _settings_busy() -> HTTPException:
    return HTTPException(status_code=409, detail={"code": "game_settings_busy", "retryable": True})


@contextmanager
def _settings_transaction(db: Session, deadline: Optional[float]) -> Iterator[None]:
    """Keep the shorter lock wait local to a chapter-length PATCH, including COMMIT."""
    if deadline is None:
        with db.begin():
            yield
        return
    try:
        with ExitStack() as scope:
            bind = db.get_bind()
            if bind.dialect.name == "sqlite":
                conn = cast(Connection, bind)
                driver = cast(sqlite3.Connection, conn.connection.driver_connection)
                previous = int(driver.execute("PRAGMA busy_timeout").fetchone()[0])
                if previous > 200:
                    driver.execute("PRAGMA busy_timeout=200")
                    scope.callback(driver.execute, f"PRAGMA busy_timeout={previous}")
            with db.begin():
                if bind.dialect.name == "postgresql":
                    db.execute(text("SET LOCAL lock_timeout = '200ms'"))
                yield
                # A queued worker can outlive the client's ten-second PATCH.
                if monotonic() >= deadline:
                    raise _settings_busy()
    except OperationalError as exc:
        from src.services.story_voice_repository import is_sqlite_contention

        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if is_sqlite_contention(exc) or sqlstate == "55P03":
            raise _settings_busy() from exc
        raise


def _persist_settings(
    game_id: int, user_id: int, req: UpdateGameSettingsRequest, loop: Optional[GameLoop],
    db: Session, deadline: Optional[float],
) -> None:
    previous_quality = loop.quality_level if loop else None
    previous_generator = loop.ai_generator if loop else None
    live_changed = False
    saved: Dict[str, Any] = {}
    try:
        with _settings_transaction(db, deadline):
            game = StateRepository._lock_game_for_projection_merge(db, game_id)
            if deadline is not None and monotonic() >= deadline:
                raise _settings_busy()
            if game is None or game.user_id != user_id:
                raise HTTPException(status_code=404, detail="Game not found or not owned by user")
            if loop is None:
                latest = (
                    db.query(GameState.state_json).filter_by(game_id=game_id)
                    .order_by(GameState.state_id.desc()).first()
                )
                raw = latest[0] if latest else game.initial_state
                if not isinstance(raw, dict):
                    raise HTTPException(status_code=409, detail="invalid_game_state")
                saved = raw

            changed = False
            if req.daily_chapter_length is not None:
                # Match the v2 migration performed when resuming an older save.
                state = loop.player_state if loop else PlayerState.from_dict(saved)
                changed = _set_chapter_length(game, state, req.daily_chapter_length)
            if req.constraint_level is not None:
                changed = changed or bool(game.constraint_level != req.constraint_level)
                if loop:
                    live_changed = True
                    loop.set_quality_level(req.constraint_level)
                setattr(game, "constraint_level", req.constraint_level)
            if changed and req.daily_chapter_length is not None and get_feature("daily_recommended_prefetch"):
                from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository

                # No worker may observe the new budget alongside an old active lease.
                DailyRecommendedPrefetchRepository(db).invalidate_game(game_id)
    except Exception:
        if loop and live_changed and previous_quality is not None:
            loop.set_quality_level(previous_quality, ai_generator=previous_generator)
        raise

    if req.daily_chapter_length is not None:
        if loop and loop.player_state:
            loop.player_state.daily_chapter_length = req.daily_chapter_length
            event = loop.current_event
            if (
                changed and get_feature("daily_recommended_prefetch") and event
                and sum(option.likely_choice for option in event.options) == 1
            ):
                from src.api.routers.gameplay.sse_helpers import submit_background_job
                from src.services.daily_recommended_prefetch import ensure_daily_recommended_prefetch

                # Rebuilding speculation can wait on its own database connection.
                def rebuild() -> None:
                    ensure_daily_recommended_prefetch(game_id=game_id, user_id=user_id, game_loop=loop)

                submit_background_job("daily-prefetch-settings", rebuild)
        return
    if changed and loop:
        from src.services.daily_recommended_prefetch import (
            refresh_daily_recommended_prefetch_for_current_event,
        )

        refresh_daily_recommended_prefetch_for_current_event(
            game_id=game_id, user_id=user_id, game_loop=loop,
        )
    elif changed:
        _invalidate_daily_prefetch_for_saved_state(game_id=game_id, state_data=saved)


@router.patch("/{game_id}/settings", response_model=MessageResponse)
async def update_game_settings(
    game_id: int,
    req: UpdateGameSettingsRequest,
    user_id: int = Depends(get_current_user),
) -> MessageResponse:
    """Persist game-scoped settings without creating a story revision."""
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    deadline = monotonic() + 5 if req.daily_chapter_length is not None else None
    admission = Future[None]() if deadline is not None else None

    def persist_and_rebind() -> None:
        with ExitStack() as held:
            if admission is not None:
                # A cancelled HTTP request can leave this worker blocked in
                # connect(). Keep capacity reserved until its checkout is returned.
                if not _chapter_length_slots.acquire(blocking=False):
                    raise _settings_busy()
                held.callback(_chapter_length_slots.release)
            db = held.enter_context(SessionLocal())
            if admission is not None:
                # Do not hold gameplay locks while queued for a pooled connection.
                bind = db.get_bind()
                try:
                    if isinstance(bind, Engine):
                        db.bind = held.enter_context(bind.connect())
                except PoolTimeout as exc:
                    raise _settings_busy() from exc
                if admission.cancelled():
                    return

            def acquire(lock: Any) -> None:
                if not lock.acquire(blocking=deadline is None):
                    raise _settings_busy()
                held.callback(lock.release)

            acquire(_get_game_state_lock(game_id))
            try:
                game_session = session_store.get(game_id, user_id=user_id, blocking=deadline is None)
            except BlockingIOError as exc:
                raise _settings_busy() from exc
            require_confirmed_session(game_session)
            loop = game_session.game_loop if game_session else None
            if loop is not None and loop.game_id != game_id:
                raise HTTPException(status_code=409, detail="stale_game_session")
            if loop:
                acquire(loop._daily_mutation_lock)
            if admission is not None and not admission.set_running_or_notify_cancel():
                return
            _persist_settings(game_id, user_id, req, loop, db, deadline)

    if admission is None:
        await asyncio.to_thread(persist_and_rebind)
    else:
        work = asyncio.create_task(asyncio.to_thread(persist_and_rebind))
        try:
            _, pending = await asyncio.wait({work}, timeout=0.75)
            # Cancelling to_thread alone leaves its worker free to write later.
            # The worker claims the transaction only after acquiring all locks.
            if pending and admission.cancel():
                work.cancel()
                raise _settings_busy()
            await work
        except asyncio.CancelledError:
            admission.cancel()
            work.cancel()
            raise
    return MessageResponse(success=True, message="Settings updated")


# ==================== 叙事风格设置 ====================


class NarrativeStyleOption(BaseModel):
    style_id: str
    style_name: str
    description: str = ""


class NarrativeStyleResponse(BaseModel):
    style_id: str
    style_name: str


class UpdateNarrativeStyleRequest(BaseModel):
    style_id: str


@router.get("/{game_id}/narrative-style-options")
async def list_narrative_style_options(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """返回所有可用的叙事风格列表。"""
    loader = get_default_loader()
    style_ids = loader.get_all_style_ids()
    options = []
    for sid in sorted(style_ids):
        manifest = loader.get_style(sid)
        if manifest:
            options.append(
                NarrativeStyleOption(
                    style_id=manifest.style_id,
                    style_name=manifest.style_name,
                    description=manifest.description,
                )
            )
    return options


@router.get("/{game_id}/narrative-style", response_model=NarrativeStyleResponse)
async def get_narrative_style(
    game_id: int,
    user_id: int = Depends(get_current_user),
):
    """获取当前游戏的叙事风格。"""
    db_session = SessionLocal()
    try:
        game = (
            db_session.query(Game).filter(Game.game_id == game_id, Game.user_id == user_id).first()
        )
        if not game:
            raise HTTPException(status_code=404, detail="Game not found")

        style_id = str(game.narrative_style_id or "chinese_classic_saga")
        style_name = style_id
        manifest = get_style(style_id)
        if manifest:
            style_name = manifest.style_name

        return NarrativeStyleResponse(style_id=style_id, style_name=style_name)
    finally:
        db_session.close()


@router.put("/{game_id}/narrative-style", response_model=MessageResponse)
async def update_narrative_style(
    game_id: int,
    req: UpdateNarrativeStyleRequest,
    user_id: int = Depends(get_current_user),
):
    """更新游戏的叙事风格。"""
    # 验证 style_id 有效
    manifest = get_style(req.style_id)
    if not manifest:
        raise HTTPException(status_code=400, detail=f"Unknown style_id: {req.style_id}")

    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    with _get_game_state_lock(game_id):
        game_session = session_store.get(game_id, user_id=user_id)
        require_confirmed_session(game_session)
        db_session = SessionLocal()
        try:
            game = (
                db_session.query(Game).filter(Game.game_id == game_id, Game.user_id == user_id).first()
            )
            if not game:
                raise HTTPException(status_code=404, detail="Game not found")

            setting_changed = game.narrative_style_id != req.style_id
            game.narrative_style_id = req.style_id  # type: ignore[assignment]
            db_session.commit()
        finally:
            db_session.close()

        if game_session and game_session.game_loop:
            from src.services.daily_recommended_prefetch import (
                refresh_daily_recommended_prefetch_for_current_event,
            )

            game_session.game_loop.narrative_style_id = req.style_id  # type: ignore[attr-defined]
            if game_session.game_loop.player_state:
                game_session.game_loop.player_state.narrative_style_id = req.style_id
            if setting_changed:
                refresh_daily_recommended_prefetch_for_current_event(
                    game_id=game_id,
                    user_id=user_id,
                    game_loop=game_session.game_loop,
                )
        elif setting_changed:
            state_data = get_db().load_saved_game(game_id, user_id)
            if isinstance(state_data, dict):
                _invalidate_daily_prefetch_for_saved_state(
                    game_id=game_id,
                    state_data=state_data,
                )

    return MessageResponse(success=True, message="Narrative style updated")


@router.delete("/save-point/{state_id}", response_model=MessageResponse)
async def delete_save_point(
    state_id: int,
    user_id: int = Depends(get_current_user),
):
    """
    ★ 删除存档点。
    """
    db = get_db()
    success = db.delete_save_point(state_id, user_id)

    if not success:
        raise HTTPException(status_code=404, detail="Save point not found or not owned by user")

    return MessageResponse(message="Save point deleted")
