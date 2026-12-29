"""Save point repository for time rewind save system."""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Union

from sqlalchemy import func
from sqlalchemy.orm import Session, aliased

from src.database.game_repository import saved_story_settings
from src.database.collection_snapshot import (
    CollectionImageRef,
    card_key,
    decode_collection_state,
    encoded_collection_images,
    new_game_state,
)
from src.database.models import Game, GameState, SessionLocal
from src.observability.diagnostics import exception_metadata

if TYPE_CHECKING:
    from src.game.state import PlayerState

logger = logging.getLogger(__name__)


def snapshot_digest(data: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _source_digest(state: Dict[str, Any], encoded: Optional[Union[bytes, str]]) -> str:
    # Bind confirmation to the original encoding, including unsupported or
    # damaged data. Two different unreadable snapshots are not interchangeable.
    raw = encoded.encode() if isinstance(encoded, str) else encoded
    media = hashlib.sha256(raw).hexdigest() if raw is not None else None
    return snapshot_digest({"state": state, "images": media})


@dataclass(frozen=True)
class SavePointSource:
    """Only the owned snapshot selected against this exact head can become current."""

    game_id: int
    user_id: int
    state_id: int
    head_id: int
    digest: str
    settings_digest: str
    images: Optional[tuple[CollectionImageRef, ...]]
    unknown_cards: frozenset[str] = frozenset()

    def knows_collection_card(self, kind: str, name: str) -> bool:
        """Only a known card may be switched or cleared on restoration."""
        if self.images is None:
            return False
        if not self.unknown_cards:
            return True
        if kind in self.unknown_cards:
            return any(ref.kind == kind and ref.name == name for ref in self.images)
        return card_key(kind, name) not in self.unknown_cards

    def matches(self, db: Session, locked_game: Game) -> bool:
        # These fields can change independently of the latest GameState.
        if snapshot_digest(saved_story_settings(locked_game)) != self.settings_digest:
            return False
        row = (
            db.query(GameState.state_json, encoded_collection_images(db))
            .filter(GameState.game_id == self.game_id, GameState.state_id == self.state_id)
            .with_for_update()
            .one_or_none()
        )
        if row is None or not isinstance(row[0], dict):
            return False
        # Check both the original bytes and the exact server-owned references
        # that will be used at commit. No client-supplied media identifier counts.
        return (
            _source_digest(row[0], row[1]) == self.digest
            and decode_collection_state(row[1]) == (self.images, self.unknown_cards)
        )


class SavePointRepository:
    """Repository for time rewind save point operations."""

    def create_save_point(
        self,
        game_id: int,
        user_id: int,
        player_state: "PlayerState",
        save_name: Optional[str] = None,
        *,
        snapshot_guard: Optional[Callable[[Session], bool]] = None,
    ) -> Optional[int]:
        """
        ★ 创建存档点（手动存档）。

        与自动快照不同，存档点会被持久化展示，用户可以随时回溯。

        Args:
            game_id: 游戏ID
            user_id: 用户ID（验证权限）
            player_state: 当前玩家状态
            save_name: 存档名称（可选）

        Returns:
            存档点ID，失败返回None
        """
        from src.database.state_repository import StaleGameState, StateRepository

        db = SessionLocal()
        try:
            game = StateRepository._lock_game_for_projection_merge(db, game_id)
            if game is None or game.user_id != user_id:
                logger.warning(
                    f"create_save_point: Game {game_id} not found or not owned by user {user_id}"
                )
                return None

            StateRepository.require_save_branch(db, game_id, player_state)
            if snapshot_guard is not None and not snapshot_guard(db):
                raise StaleGameState("stale_save_point")

            # 创建存档点
            save_point = new_game_state(
                db, game_id=game_id,
                week=player_state.week,
                age=player_state.age,
                state_json=player_state.to_dict(),
                is_save_point=True,
                save_name=save_name,
            )
            db.add(save_point)

            # 更新 Game 表的 updated_at
            game.updated_at = datetime.utcnow()  # type: ignore[assignment]

            db.commit()
            db.refresh(save_point)

            logger.info(
                f"create_save_point: Created save_point {save_point.state_id} for game {game_id}"
            )
            return int(save_point.state_id)  # type: ignore[arg-type, return-value]
        except StaleGameState:
            db.rollback()
            raise
        except Exception as e:
            logger.error(
                "Failed to create save point game_id=%s error_type=%s",
                game_id, type(e).__name__, extra=exception_metadata(e),
            )
            db.rollback()
            return None
        finally:
            db.close()

    def list_save_points(self, game_id: int, user_id: int) -> List[Dict[str, Any]]:
        """
        ★ 列出游戏的所有存档点。

        Args:
            game_id: 游戏ID
            user_id: 用户ID（验证权限）

        Returns:
            存档点列表
        """
        db = SessionLocal()
        try:
            # 验证游戏属于该用户
            game = db.query(Game).filter(Game.game_id == game_id, Game.user_id == user_id).first()

            if not game:
                return []

            # 查询所有存档点
            save_points = (
                db.query(GameState)
                .filter(
                    GameState.game_id == game_id,
                    GameState.is_save_point.is_(True),
                )
                .order_by(GameState.created_at.desc())
                .all()
            )

            result = []
            for sp in save_points:
                state: dict = sp.state_json or {}  # type: ignore[assignment]
                result.append(
                    {
                        "state_id": sp.state_id,
                        "game_id": sp.game_id,
                        "week": sp.week,
                        "age": sp.age,
                        "save_name": sp.save_name,
                        "created_at": sp.created_at,
                        "player_name": state.get("player_name", "未命名"),
                    }
                )

            return result
        finally:
            db.close()

    def select_save_point(
        self, state_id: int, user_id: int
    ) -> Optional[tuple[SavePointSource, Dict[str, Any]]]:
        """Read the source, owner and current head in a single database snapshot."""
        head = aliased(GameState)
        with SessionLocal() as db:
            latest = (
                db.query(func.max(head.state_id))
                .filter(head.game_id == GameState.game_id)
                .correlate(GameState)
                .scalar_subquery()
            )
            selected = (
                db.query(GameState, Game, latest, encoded_collection_images(db))
                .join(Game, Game.game_id == GameState.game_id)
                .filter(GameState.state_id == state_id, Game.user_id == user_id)
                .one_or_none()
            )
            if selected is None:
                return None
            point, game, head_id, images = selected
            settings = saved_story_settings(game)
            if not isinstance(point.state_json, dict) or not point.state_json:
                return None
            source = SavePointSource(
                int(point.game_id), user_id, state_id, int(head_id),
                _source_digest(point.state_json, images),
                snapshot_digest(settings), *decode_collection_state(images),
            )
            data = {**point.state_json, "_game_id": source.game_id, **settings}
            data.pop("collection_images", None)  # Only the separate server-owned column is authoritative.
            if point.is_save_point is True:
                data["_loaded_save_point_state_id"] = state_id
            return source, data

    def load_save_point(self, state_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        selected = self.select_save_point(state_id, user_id)
        return selected[1] if selected is not None else None

    def delete_save_point(self, state_id: int, user_id: int) -> bool:
        """
        ★ 删除存档点。

        Args:
            state_id: 存档点ID
            user_id: 用户ID（验证权限）

        Returns:
            是否成功
        """
        db = SessionLocal()
        try:
            # 查询存档点并验证权限
            save_point = (
                db.query(GameState)
                .filter(
                    GameState.state_id == state_id,
                    GameState.is_save_point == True,  # noqa: E712
                )
                .first()
            )

            if not save_point:
                return False

            # 验证游戏属于该用户
            game = (
                db.query(Game)
                .filter(Game.game_id == save_point.game_id, Game.user_id == user_id)
                .first()
            )

            if not game:
                return False

            from src.services.image.collection_retirement import release_retired_images

            game_id = int(save_point.game_id)
            db.delete(save_point)
            db.commit()
            release_retired_images(db, game_id)
            return True
        finally:
            db.close()

    def get_all_states_for_game(
        self, game_id: int, user_id: int, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        ★ 获取游戏的所有状态快照（用于时间线展示）。

        包括自动快照和手动存档点。

        Args:
            game_id: 游戏ID
            user_id: 用户ID（验证权限）
            limit: 最大返回数量

        Returns:
            状态快照列表
        """
        db = SessionLocal()
        try:
            # 验证游戏属于该用户
            game = db.query(Game).filter(Game.game_id == game_id, Game.user_id == user_id).first()

            if not game:
                return []

            # 查询所有状态快照
            states = (
                db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.created_at.desc())
                .limit(limit)
                .all()
            )

            result = []
            for s in states:
                state: dict = s.state_json or {}  # type: ignore[assignment]
                result.append(
                    {
                        "state_id": s.state_id,
                        "game_id": s.game_id,
                        "week": s.week,
                        "age": s.age,
                        "is_save_point": s.is_save_point,
                        "save_name": s.save_name,
                        "created_at": s.created_at,
                        "player_name": state.get("player_name", "未命名"),
                    }
                )

            return result
        finally:
            db.close()
