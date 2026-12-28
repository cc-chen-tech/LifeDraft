"""Guard manual and ending reviews when another session changes a save."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from src.api.services.generation_snapshot import _saved_state
from src.api.session_store import GameLoopSession, session_store
from src.database.models import Game, GameState, SessionLocal
from src.database.state_repository import StaleGameState
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.life_history import life_history

SaveVersion = tuple[int, Optional[datetime]]


def save_version(db: Session, game_id: int, user_id: Optional[int]) -> SaveVersion:
    """Use append order even if several snapshots share one timestamp."""
    row = (
        db.query(Game.user_id, GameState.state_id, GameState.created_at)
        .outerjoin(GameState, GameState.game_id == Game.game_id)
        .filter(Game.game_id == game_id)
        .order_by(GameState.state_id.desc()).first()
    )
    if row is None or row[0] != user_id:
        raise StaleGameState("stale_review")
    return int(row[1] or 0), row[2]


def discard_stale_session(
    session: GameLoopSession, loop: GameLoop, matches: Callable[[PlayerState], bool],
) -> None:
    """Allow the next explicit load to recover without restoring on a poll."""
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    # A settlement can temporarily get ahead of its database write. Wait
    # for it, then recheck both sides before dropping this particular loop.
    with _get_game_state_lock(session.game_id), loop._daily_mutation_lock:
        # A preview deliberately differs from the committed story until
        # confirmation. It owns a separate session under the same game ID.
        if session.preview is not None:
            return
        live = loop.get_state()
        if session.game_loop is not loop or session.retired or live is None or not matches(live):
            return
        with SessionLocal() as db:
            try:
                save_version(db, session.game_id, session.user_id)
                if matches(_saved_state(db, session.game_id)):
                    return
            except StaleGameState:
                pass
        if loop.get_state() is live and matches(live):
            session_store.remove_if_current(session, loop)


@dataclass
class LifeSummarySource:
    game_id: int
    user_id: Optional[int]
    weeks: Optional[int]
    branch: Optional[str]
    history: list[dict[str, Any]]
    _checked: Optional[SaveVersion] = field(default=None, init=False)

    @classmethod
    def capture(
        cls, game_id: int, user_id: Optional[int], weeks: Optional[int], player: Any,
    ) -> "LifeSummarySource":
        return cls(
            game_id, user_id, weeks, getattr(player, "save_branch", None), life_history(player, weeks)
        )

    def matches(self, player: Any) -> bool:
        return (
            getattr(player, "save_branch", None) == self.branch
            and life_history(player, self.weeks) == self.history
        )

    def saved(self, *, fresh: bool = False) -> bool:
        """Read the full source at submission and delivery, including cached replies.

        Between windows a cheap owner and snapshot check suffices. Re-read a
        changed snapshot so unrelated background enrichment can still succeed.
        Never hold the database connection across a provider request.
        """
        try:
            with SessionLocal() as db:
                version = save_version(db, self.game_id, self.user_id)
                if not fresh and version[0] and version == self._checked:
                    return True
                saved = _saved_state(db, self.game_id)
        except StaleGameState:
            return False
        if not self.matches(saved):
            return False
        self._checked = version
        return True
