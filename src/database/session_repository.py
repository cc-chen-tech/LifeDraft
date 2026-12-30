"""Session repository for active game session management."""

from contextlib import nullcontext
from typing import ContextManager, Optional

from src.database.models import Game, SessionLocal, User


class SessionRepository:
    """Repository for active game session management."""

    def set_active_game(
        self, user_id: int, game_id: int, *, commit_guard: Optional[ContextManager[None]] = None,
    ) -> bool:
        """
        ★ 设置用户当前活跃的游戏ID。

        用于服务端会话恢复：当用户重新访问时，可以从这里获取最近的游戏ID。

        Args:
            user_id: 用户ID
            game_id: 游戏ID

        Returns:
            是否成功
        """
        db = SessionLocal()
        try:
            owned = db.query(Game.game_id).filter_by(game_id=game_id, user_id=user_id)
            users = db.query(User).filter(User.user_id == user_id)
            active = users.filter(User.last_active_game_id == game_id, owned.exists()).first()
            if active is None:
                # SQLite serializes writers and must check ownership inside
                # the UPDATE. On row-locking databases also fence deletion.
                changed = users.filter(owned.with_for_update().exists()).update(
                    {User.last_active_game_id: game_id}, synchronize_session=False
                )
                if changed != 1:
                    return False
            # Verify even a read-only activation. A lost owner aborts a pending
            # write without restoring an obsolete pointer.
            with commit_guard if commit_guard is not None else nullcontext():
                if active is None:
                    db.commit()
            return True
        finally:
            db.close()

    def get_active_game(self, user_id: int) -> Optional[int]:
        """
        ★ 获取用户当前活跃的游戏ID。

        用于服务端会话恢复：当localStorage失效时，可以从这里获取最近的游戏ID。

        Args:
            user_id: 用户ID

        Returns:
            游戏ID，如果没有则返回 None
        """
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.user_id == user_id).first()
            if user and user.last_active_game_id:
                # 验证游戏是否仍然存在且属于该用户
                game = (
                    db.query(Game)
                    .filter(
                        Game.game_id == user.last_active_game_id,
                        Game.user_id == user_id,
                    )
                    .first()
                )
                if game:
                    return int(user.last_active_game_id)  # type: ignore[arg-type, return-value]
                else:
                    # 游戏已被删除，清除引用
                    db.query(User).filter(
                        User.user_id == user_id, User.last_active_game_id == user.last_active_game_id
                    ).update({User.last_active_game_id: None}, synchronize_session=False)
                    db.commit()
            return None
        finally:
            db.close()

    def clear_active_game(self, user_id: int, *, expected_game_id: Optional[int] = None) -> bool:
        """
        ★ 清除用户的活跃游戏ID。

        在游戏结束或用户主动退出时调用。

        Args:
            user_id: 用户ID

        Returns:
            是否成功
        """
        db = SessionLocal()
        try:
            target = db.query(User).filter(User.user_id == user_id)
            if expected_game_id is not None:
                target = target.filter(User.last_active_game_id == expected_game_id)
            cleared = target.update({User.last_active_game_id: None}, synchronize_session=False)
            db.commit()
            return cleared == 1
        finally:
            db.close()
