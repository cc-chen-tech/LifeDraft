"""Game repository for game CRUD operations."""

import logging
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from config.feature_flags import get_feature
from src.database.models import (
    DailyRecommendedPrefetch,
    DailyWorldProjection,
    Ending,
    Game,
    GameState,
    SessionLocal,
    User,
    get_db,
)
from src.game.daily_chapter_length import DailyChapterLength

logger = logging.getLogger(__name__)


def game_chapter_length(game: Game) -> DailyChapterLength:
    """The preference belongs to the game, never to a rewound chapter."""
    initial: Dict[str, Any] = game.initial_state if isinstance(game.initial_state, dict) else {}
    if (
        get_feature("daily_listening_length") and game.language == "zh"
        and initial.get("daily_chapter_length") == "listen"
    ):
        return "listen"
    return "standard"


def current_chapter_length(db: Session, game_id: int) -> DailyChapterLength:
    """Read just the preference when a hot session or worker holds an older snapshot."""
    if get_feature("daily_listening_length"):
        value = (
            db.query(Game.initial_state["daily_chapter_length"].as_string())
            .filter(Game.game_id == game_id, Game.language == "zh").scalar()
        )
        if value == "listen":
            return "listen"
    return "standard"


def saved_story_settings(game: Game) -> Dict[str, str]:
    """Apply the same authoritative overrides to a resume and a historical preview."""
    fields = {"constraint_level": str(game.constraint_level or "expert")}
    if game_chapter_length(game) == "listen":
        fields["daily_chapter_length"] = "listen"
    if game.language in ("en", "zh"):
        fields["language"] = str(game.language)
    initial: Dict[str, Any] = game.initial_state if isinstance(game.initial_state, dict) else {}
    style = game.narrative_style_id or initial.get("narrative_style_id")
    if style:
        fields["narrative_style_id"] = str(style)
    return fields


class GameRepository:
    """Repository for game-related database operations."""

    def create_game(
        self,
        language: str = "en",
        initial_state: Optional[Dict[str, Any]] = None,
        user_id: Optional[int] = None,
        narrative_style_id: Optional[str] = None,
        constraint_level: Optional[str] = None,
        db: Optional[Session] = None,
    ) -> int:
        """
        Create a new game record.

        Args:
            language: Language code
            initial_state: Initial player state
            user_id: 用户ID(可选)
            narrative_style_id: 叙事风格ID(可选)
            constraint_level: 叙事质量级别(可选)，默认 expert
            db: 可选的数据库会话，用于测试注入

        Returns:
            Game ID
        """
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            game = Game(
                language=language,
                initial_state=initial_state or {},
                user_id=user_id,
                narrative_style_id=narrative_style_id,
                constraint_level=constraint_level or "expert",
            )
            db.add(game)
            db.commit()
            db.refresh(game)
            return int(game.game_id)
        finally:
            if close_db:
                db.close()

    def get_game(self, game_id: int, user_id: Optional[int] = None) -> Optional[Game]:
        """
        Get game record.

        Args:
            game_id: Game ID
            user_id: 用户ID，如果提供则验证所有权

        Returns:
            Game object or None
        """
        db = SessionLocal()
        try:
            query = db.query(Game).filter(Game.game_id == game_id)
            # 如果提供了 user_id，验证所有权
            if user_id is not None:
                query = query.filter(Game.user_id == user_id)
            return query.first()
        finally:
            db.close()

    def list_games(self, limit: int = 50, user_id: Optional[int] = None) -> List[Game]:
        """
        List recent games.

        Args:
            limit: Maximum number of games to return
            user_id: 用户ID，如果提供则只返回该用户的游戏
        """
        db = SessionLocal()
        try:
            query = db.query(Game)
            if user_id is not None:
                query = query.filter(Game.user_id == user_id)
            return query.order_by(Game.created_at.desc()).limit(limit).all()
        finally:
            db.close()

    def list_saved_games(self, user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """
        获取用户的已保存游戏列表（包含详细信息）。

        ★ 性能优化：使用数据库层面 json_extract 提取字段，
        避免加载整个 state_json（平均 1.1MB）到 Python 内存。
        实测从 66ms 优化到 5ms（12 倍提升）。

        Args:
            user_id: 用户ID
            limit: 最大返回数量

        Returns:
            游戏详情列表
        """
        db = SessionLocal()
        try:
            # 子查询：找到每个游戏的最新 state_id
            latest_state_subquery = (
                db.query(
                    GameState.game_id,
                    func.max(GameState.state_id).label("max_state_id"),
                )
                .group_by(GameState.game_id)
                .subquery()
            )

            # ★ 优化：只选择需要的列，用 json_extract 在数据库层提取 JSON 字段
            # 避免加载整个 state_json（可能 3.4MB）到 Python 内存
            initial_state_json = func.coalesce(Game.initial_state, "{}")
            latest_state_json = func.coalesce(GameState.state_json, "{}")

            # 日历模式保留 legacy week=0 作为兼容字段，存档列表的显示周数
            # 必须使用 timeline.week_number（1-based），再转换成前端约定的 0-based week。
            latest_legacy_week = func.json_extract(latest_state_json, "$.week")
            initial_legacy_week = func.json_extract(initial_state_json, "$.week")
            latest_timeline_week = func.json_extract(
                latest_state_json, "$.timeline.week_number"
            )
            initial_timeline_week = func.json_extract(
                initial_state_json, "$.timeline.week_number"
            )
            latest_display_week = func.coalesce(
                case(
                    (latest_timeline_week.isnot(None), latest_timeline_week - 1),
                    else_=latest_legacy_week,
                ),
                latest_legacy_week,
            )
            initial_display_week = func.coalesce(
                case(
                    (initial_timeline_week.isnot(None), initial_timeline_week - 1),
                    else_=initial_legacy_week,
                ),
                initial_legacy_week,
            )

            # Changing a draft's origin also writes a GameState. Only advertise
            # a daily save as playable after a first event, a recoverable
            # generation, or a committed choice. Legacy rounds keep their rule.
            has_progress = case(
                (
                    func.json_extract(latest_state_json, "$.timeline.version") == 2,
                    (func.json_extract(latest_state_json, "$.timeline.day_index") > 0)
                    | func.json_extract(latest_state_json, "$.current_event_data.event_id").isnot(None)
                    | func.json_extract(latest_state_json, "$.resume_view.phase").in_(
                        ("generating", "failed", "options", "result", "summary", "ending")
                    ),
                ),
                else_=GameState.state_id.isnot(None),
            )

            results = (
                db.query(
                    Game.game_id,
                    Game.created_at,
                    Game.updated_at,
                    Game.initial_state,
                    # 使用 json_extract 在数据库层提取 player_name/week/age
                    # COALESCE 链：最新 state > initial_state > 默认值
                    # ★ Bug #28 修复：使用 nullif 处理空字符串，确保 player_name 为空时回退到 initial_state
                    func.coalesce(
                        func.nullif(func.json_extract(latest_state_json, "$.player_name"), ""),
                        func.nullif(func.json_extract(initial_state_json, "$.player_name"), ""),
                        "",
                    ).label("player_name"),
                    func.coalesce(latest_display_week, initial_display_week, 1).label(
                        "week"
                    ),
                    func.coalesce(
                        func.json_extract(latest_state_json, "$.age"),
                        func.json_extract(initial_state_json, "$.age"),
                        22,
                    ).label("age"),
                    has_progress.label("has_progress"),
                )
                .outerjoin(
                    latest_state_subquery,
                    Game.game_id == latest_state_subquery.c.game_id,
                )
                .outerjoin(
                    GameState,
                    GameState.state_id == latest_state_subquery.c.max_state_id,
                )
                .filter(Game.user_id == user_id)
                .filter(Game.ending_type.is_(None))
                .order_by(Game.updated_at.desc(), Game.game_id.desc())
                .limit(limit)
                .all()
            )

            # 转换为原有返回格式
            return [
                {
                    "game_id": r.game_id,
                    "player_name": r.player_name or "",
                    "week": r.week if r.week is not None else 1,
                    "age": r.age if r.age is not None else 22,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                    "has_progress": bool(r.has_progress),
                }
                for r in results
            ]
        finally:
            db.close()

    def delete_saved_game(self, game_id: int, user_id: int) -> bool:
        """
        删除已保存的游戏（验证用户权限）。

        Args:
            game_id: 游戏ID
            user_id: 用户ID

        Returns:
            是否成功
        """
        db = SessionLocal()
        try:
            owned = db.query(Game).filter(Game.game_id == game_id, Game.user_id == user_id)
            if db.get_bind().dialect.name == "sqlite":
                # Obtain the writer before loading children or revoking leases.
                if not owned.update({Game.updated_at: Game.updated_at}, synchronize_session=False):
                    return False
            game = owned.with_for_update().one_or_none()
            if game is None:
                return False

            # Withdraw only the deleted game's outstanding work. Retain the
            # historical projection and attempt rows for audit.
            db.query(DailyWorldProjection).filter(
                DailyWorldProjection.game_id == game_id,
                DailyWorldProjection.status.in_(
                    ("pending", "running", "failed_retryable", "ready", "ready_no_change")
                ),
            ).update(
                {"status": "superseded", "lease_owner": None, "lease_expires_at": None},
                synchronize_session=False,
            )
            db.query(DailyRecommendedPrefetch).filter(
                DailyRecommendedPrefetch.game_id == game_id,
                DailyRecommendedPrefetch.status.notin_(("failed", "invalidated", "consumed")),
            ).update(
                {
                    DailyRecommendedPrefetch.status: "invalidated",
                    DailyRecommendedPrefetch.lease_token: None,
                    DailyRecommendedPrefetch.lease_expires_at: None,
                },
                synchronize_session=False,
            )
            db.query(User).filter(
                User.user_id == user_id, User.last_active_game_id == game_id
            ).update({"last_active_game_id": None}, synchronize_session=False)
            db.delete(game)
            db.commit()
            return True
        finally:
            db.close()

    def save_ending(
        self,
        game_id: int,
        final_state: Dict[str, Any],
        ending_type: str,
        summary: str,
        achievements: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Save game ending.

        Args:
            game_id: Game ID
            final_state: Final player state
            ending_type: Type of ending
            summary: Ending summary text
            achievements: Achievements dictionary
        """
        from src.database.state_repository import StateRepository

        with get_db() as db:
            game = StateRepository._lock_game_for_projection_merge(db, game_id)
            if game is None:
                raise ValueError("game_not_found")
            self._store_ending(game, final_state, ending_type, summary, achievements)
            db.commit()

    @staticmethod
    def _store_ending(
        game: Game,
        final_state: Dict[str, Any],
        ending_type: str,
        summary: str,
        achievements: Optional[Dict[str, Any]],
    ) -> None:
        # One canonical ending per game, even after a rewind and a new ending.
        game.final_state = final_state  # type: ignore[assignment]
        game.ending_type = ending_type  # type: ignore[assignment]
        game.ending_summary = summary  # type: ignore[assignment]
        if game.ending is None:
            game.ending = Ending(game_id=game.game_id)
        game.ending.final_state = final_state
        game.ending.ending_type = ending_type
        game.ending.summary = summary
        game.ending.achievements = achievements or {}

    def ending_for(
        self, game_id: int, user_id: Optional[int], signature: str,
        project: Callable[[Session, Optional[str]], Optional[Dict[str, Any]]],
        result: Optional[Dict[str, Any]] = None, *, read_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Read or publish under the same writer lock as choices and rewinds."""
        from src.database.state_repository import StaleGameState, StateRepository

        with SessionLocal.begin() as db:
            if read_only:
                game, result = db.get(Game, game_id), None
            else:
                game = StateRepository._lock_game_for_projection_merge(db, game_id)
            if game is None or game.user_id != user_id:
                raise StaleGameState("stale_ending")
            existing = game.ending
            state = existing.final_state if existing else None
            cached = isinstance(state, dict) and state.get("_ending_source") == signature
            text = existing.summary if cached else result["summary"] if result else None
            # The accepted narrative is immutable for this source. Derived
            # collection data can arrive later, even after the first read.
            result = project(db, text)
            if not read_only and result is not None:
                self._store_ending(
                    game,
                    {
                        **result["final_stats"],
                        "_ending_name": result["ending_name"],
                        "_ending_source": signature,
                        "life_review": result["life_review"],
                        "achievements": result["achievements"],
                    },
                    result["ending_type"], result["summary"], result["achievements"],
                )
            if not read_only and result is not None and user_id is not None:
                db.query(User).filter(
                    User.user_id == user_id, User.last_active_game_id == game_id
                ).update({"last_active_game_id": None}, synchronize_session=False)
            return result
