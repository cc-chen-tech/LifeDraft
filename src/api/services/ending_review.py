"""Coordinate one final review per save without blocking the API during model I/O."""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy.orm import Session

from src.api.services.generation_snapshot import _saved_state
from src.database.db import GameDatabase
from src.database.life_summary_repository import prune_summaries
from src.database.models import Game, GameState, SessionLocal
from src.database.state_repository import StaleGameState
from src.game.ending_history import review_history
from src.game.endings import EndingEvaluator
from src.game.state import PlayerState
from src.services.life_summary import LifeSummaryJob, fingerprint, summary_workers

if TYPE_CHECKING:
    from src.api.session_store import GameLoopSession

logger = logging.getLogger(__name__)


def _restored_player(player: PlayerState) -> PlayerState:
    """Apply the same defaults as GameLoop.load_game, privately."""
    if not player.characters and player.character_settings:
        player = player.model_copy(update={
            "characters": {}, "relationships": player.relationships.copy(),
        })
        player.initialize_characters_from_settings()
    return player


def ending_signature(player: PlayerState, language: str) -> str:
    """Exclude mutable extraction status, images, voice and other delivery metadata."""
    player = _restored_player(player)
    timeline = player.timeline or {}
    history = review_history(player)
    return fingerprint(
        "ending-v2", language, player.save_branch, timeline.get("start_date"),
        timeline.get("day_index"), player.week, player.age, player.character_settings,
        player.energy, player.mood, player.knowledge, player.relationships,
        len(player.characters), len(player.items), len(player.landmarks),
        history,
        None if timeline or player.day_history else (player.round_history, player.decision_history),
        None if any(item.get("story_text") for item in history)
        else (player.four_week_summaries, player.yearly_summaries),
    )


@dataclass
class EndingReview(LifeSummaryJob):
    error_status: int = 503

    def saved_result(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, poll: bool,
    ) -> Optional[dict[str, Any]]:
        """A ticket may outlive the saved branch, even in an unchanged local session."""
        def guard(transaction: Session) -> bool:
            saved = _saved_state(transaction, self.game_id)
            live = loop.get_state()
            return bool(
                session.game_loop is loop and session.ending_review is self
                and not session.retired and loop.is_game_over() and saved.is_game_over()
                and ending_signature(saved, session.language) == self.signature
                and live is not None and ending_signature(live, session.language) == self.signature
            )
        with loop._daily_mutation_lock:
            try:
                return db.ending_for(
                    self.game_id, self.user_id, self.signature, guard, read_only=poll,
                )
            except StaleGameState:
                return None

    def _head(self, transaction: Session) -> int:
        row = (
            transaction.query(Game.user_id, GameState.state_id)
            .outerjoin(GameState, GameState.game_id == Game.game_id)
            .filter(Game.game_id == self.game_id).order_by(GameState.state_id.desc()).first()
        )
        if row is None or row[0] != self.user_id:
            raise StaleGameState("stale_ending")
        return int(row[1] or 0)

    def _evaluate(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, evaluator: EndingEvaluator,
    ) -> dict[str, Any]:
        language = session.language
        with loop._daily_mutation_lock:
            source = loop.get_state()
            if source is None:
                raise StaleGameState("stale_ending")
            player = _restored_player(source.model_copy(deep=True))
            self.signature = ending_signature(player, language)
        checked_head: Optional[int] = None

        def attached() -> bool:
            return (
                session.ending_review is self and session.retired is not True
                and session.game_loop is loop and loop.get_state() is source
                and session.language == language and loop.is_game_over()
            )

        def guard(transaction: Session) -> bool:
            nonlocal checked_head
            candidate_head = self._head(transaction)
            saved = _saved_state(transaction, self.game_id)
            valid = (
                attached() and saved.is_game_over()
                and self.signature == ending_signature(saved, language)
                and self.signature == ending_signature(source, language)
            )
            if valid:
                checked_head = candidate_head
            return valid

        def current() -> bool:
            # Changes from another worker need not retire this local session.
            # Only deserialize a large save when a newer snapshot exists.
            if not attached():
                return False
            if checked_head is None:
                return True
            with SessionLocal() as transaction:
                return self._head(transaction) == checked_head or guard(transaction)

        with loop._daily_mutation_lock:
            if not attached():
                raise StaleGameState("stale_ending")
            cached = db.ending_for(self.game_id, self.user_id, self.signature, guard)
        if cached is not None:
            return cached

        evaluator.current = current
        evaluator.job = self
        result = evaluator.evaluate_ending(player, language)
        with loop._daily_mutation_lock:
            if not current():
                raise StaleGameState("stale_ending")
            # A refused part must not become a permanent template ending.
            if evaluator.ai_generator is not None and not evaluator.generated:
                raise ValueError("incomplete_ending")
            saved = db.ending_for(self.game_id, self.user_id, self.signature, guard, result)
            if saved is None:
                raise StaleGameState("stale_ending")
            return saved

    async def generate(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, evaluator: EndingEvaluator,
    ) -> None:
        try:
            self.result = await asyncio.get_running_loop().run_in_executor(
                summary_workers(), copy_context().run, self._evaluate, session, loop, db, evaluator,
            )
        except StaleGameState:
            self.error_status = 409
            self.status = "failed"
        except Exception as exc:
            logger.error("Ending review failed (%s)", type(exc).__name__)
            self.status = "failed"
        finally:
            if self.user_id is not None and self.checkpoints:
                await asyncio.to_thread(
                    prune_summaries, self.game_id, self.user_id, set(self.checkpoints)
                )
