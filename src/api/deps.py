"""Dependency injection for FastAPI endpoints."""

import logging
import os
import re
from typing import Generator, Optional, cast

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from src.api.services.generation_snapshot import STALE
from src.api.services.session_service import session_service
from src.api.session_store import GameLoopSession
from src.database.models import SessionLocal
from src.database.singletons import get_game_db, get_user_manager  # noqa: F401
from src.game.game_loop import GameLoop

logger = logging.getLogger(__name__)
_STORY_BRANCH = "X-Story-Source-Branch"


def requested_story_source(request: Request) -> Optional[str]:
    values = request.headers.getlist("X-Story-Source-SHA256")
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r"[0-9a-fA-F]{64}", values[0].strip()):
        raise HTTPException(status_code=400, detail="Invalid X-Story-Source-SHA256")
    return values[0].strip().lower()


def requested_story_branch(request: Request) -> Optional[str]:
    """An event ID, its prose and its options can survive a rewind unchanged."""
    values = request.headers.getlist(_STORY_BRANCH)
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r"original|[0-9a-f]{32}", values[0]):
        raise HTTPException(status_code=400, detail="Invalid X-Story-Source-Branch")
    return values[0]


def require_session(
    game_id: int, user_id: Optional[int], *, story_request: Optional[Request] = None,
    regeneration_source: Optional[str] = None,
) -> GameLoopSession:
    """Get a session, restoring it from persistent state when needed.

    P4-去重：此前 events/choices/summary/story 四个路由各自复制了一份
    完全相同的实现，统一收敛到这里。
    """
    # A rewind can restore identical prose, choices and revision. Ordinary
    # reads are unbound, but legacy story actions still need source checks.
    if story_request is None and regeneration_source is None:
        return session_service.get_or_restore(game_id, user_id)
    branch = requested_story_branch(story_request) if story_request is not None else None
    if branch is None:
        return session_service.get_or_restore(
            game_id, user_id, unbound_story=True, regeneration_source=regeneration_source,
        )
    return session_service.get_or_restore(game_id, user_id, source_branch=branch)


def story_action_loop(
    session: GameLoopSession, request: Request, *, identified_edit: bool = False,
) -> tuple[GameLoop, str]:
    """Bind one loop to the validated request, even if a reload reuses the wrapper."""
    loop = session.game_loop
    source = request.headers.get(_STORY_BRANCH)
    # Choices have no durable request identity. The event, version and
    # selected action can all be identical on two different branches.
    if not identified_edit and branch_replay_only(request, loop):
        raise HTTPException(status_code=409, detail=STALE)
    if session.retired or session.preview is not None or loop.player_state is None:
        raise HTTPException(status_code=409, detail=STALE)
    branch = loop.player_state.save_branch or "original"
    if source is not None and branch != source:
        raise HTTPException(status_code=409, detail=STALE)
    # The admitted branch also fences legacy responses. Only the actual
    # request header can authorize a new action on a restored branch.
    return loop, branch


def branch_replay_only(request: Request, loop: GameLoop) -> bool:
    """A legacy request on a restored branch needs an independent action receipt."""
    state = loop.player_state
    return _STORY_BRANCH not in request.headers and state is not None and bool(state.save_branch)


# JWT configuration — 必须从环境变量读取，禁止硬编码回退值
JWT_ALGORITHM = "HS256"


def _get_jwt_secret() -> str:
    """延迟获取 JWT_SECRET，首次使用时检查环境变量。"""
    secret = os.getenv("JWT_SECRET")
    if not secret:
        raise RuntimeError(
            "JWT_SECRET environment variable is required. "
            "Set it before starting the application."
        )
    return secret


# Token 有效期：7 天（游戏应用场景，用户会话需要持久化）
ACCESS_TOKEN_EXPIRE_DAYS = 7
REFRESH_TOKEN_EXPIRE_DAYS = 7  # refresh token 过期时间
JWT_EXPIRE_HOURS = ACCESS_TOKEN_EXPIRE_DAYS * 24  # 保持向后兼容

# Security scheme (optional bearer token)
_bearer = HTTPBearer(auto_error=False)

# Re-export singletons for backward compatibility
# These functions are now defined in src.database.singletons
# to break the circular dependency with session_service

# Alias for backward compatibility - external code may use get_db()
get_db = get_game_db


# ---- JWT helpers ----


def create_token(user_id: int) -> str:
    """Create a JWT token for a user."""
    from datetime import datetime, timezone, timedelta

    payload = {
        "sub": str(user_id),
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm=JWT_ALGORITHM)  # type: ignore[no-any-return]


def decode_token(token: str) -> Optional[int]:
    """Decode a JWT token and return user_id, or None if invalid."""
    try:
        payload = jwt.decode(token, _get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        user_id_str = payload.get("sub")
        if user_id_str is None:
            return None
        return int(user_id_str)
    except (JWTError, ValueError):
        return None


def verified_request_user(request: Request, token: str) -> Optional[int]:
    """Share one token verification between audit context and auth dependencies."""
    cached = request.scope.get("story2_verified_auth")
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == token:
        return cast(Optional[int], cached[1])
    user_id = decode_token(token)
    request.scope["story2_verified_auth"] = (token, user_id)
    return user_id


# ---- FastAPI dependencies ----


def _extract_token(
    request: Optional[Request], credentials: Optional[HTTPAuthorizationCredentials]
) -> Optional[str]:
    """
    从Cookie或Authorization header中提取token。

    ★ 优先级：Cookie > Authorization header
    这样可以支持iPad Safari等设备上的持久化认证。
    """
    # 1. 优先从Cookie读取
    if request is not None:
        cookie_token = request.cookies.get("auth_token")
        if cookie_token:
            return cookie_token

    # 2. 如果Cookie没有，从Authorization header读取
    if credentials is not None:
        return credentials.credentials

    return None


async def get_current_user_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> Optional[int]:
    """
    Extract user_id from Bearer token or Cookie.
    Returns None if no token or invalid token (non-throwing).

    ★ 优先从Cookie读取token，支持iPad Safari等设备上的持久化
    """
    token = _extract_token(request, credentials)
    if token is None:
        return None
    user_id = verified_request_user(request, token)
    return user_id


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> int:
    """
    Extract user_id from Bearer token or Cookie. Raises 401 if missing or invalid.

    ★ 优先从Cookie读取token，支持iPad Safari等设备上的持久化
    """
    token = _extract_token(request, credentials)

    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = verified_request_user(request, token)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user_id


def get_game_session(
    game_id: int,
    user_id: Optional[int] = None,
) -> GameLoopSession:
    """
    Get an active GameLoop session for the given game.
    Auto-restores from database if not in memory.
    Raises 404 if game not found.
    """
    return session_service.get_or_restore(game_id, user_id)


def get_session() -> Generator[Session, None, None]:
    """Get a SQLAlchemy session for router operations.

    P4-去重：此前 images/collection/voice_reading 三个路由各自复制了
    完全相同的实现，统一收敛到这里。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
