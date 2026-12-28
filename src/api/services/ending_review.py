"""Coordinate one final review per save without blocking the API during model I/O."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from src.api.services.generation_snapshot import _saved_state
from src.database.db import GameDatabase
from src.database.life_summary_repository import prune_summaries
from src.database.models import Game, SessionLocal
from src.database.state_repository import StaleGameState
from src.game.endings import EndingEvaluator
from src.game.state import PlayerState
from src.services.life_history import completed_days, life_history
from src.services.life_summary import LifeSummaryJob, fingerprint

if TYPE_CHECKING:
    from src.api.session_store import GameLoopSession

logger = logging.getLogger(__name__)


def ending_signature(player: PlayerState, language: str) -> str:
    """Exclude mutable extraction status, images, voice and other delivery metadata."""
    timeline = player.timeline or {}
    history = life_history(player)
    return fingerprint(
        "ending-v2", language, player.save_branch, timeline.get("start_date"),
        timeline.get("day_index"), player.week, player.age, player.character_settings,
        player.energy, player.mood, player.knowledge, player.relationships,
        len(player.characters), len(player.items), len(player.landmarks),
        history,
        [
            (r.get("day_index"), r.get("choice_option_index"), r.get("effects_applied"), r.get("effects"))
            for r in completed_days(player)
        ],
        [r.get("effects") for r in player.round_history if isinstance(r, dict)],
        None if any(item.get("story_text") for item in history)
        else (player.four_week_summaries, player.yearly_summaries),
    )


@dataclass
class EndingReview(LifeSummaryJob):
    error_status: int = 503

    def available(self, session: GameLoopSession, loop: Any) -> bool:
        """A ticket may outlive the saved branch, even in an unchanged local session."""
        with loop._daily_mutation_lock, SessionLocal() as db:
            game = db.get(Game, self.game_id)
            if game is None or game.user_id != self.user_id or not game.ending:
                return False
            saved = _saved_state(db, self.game_id)
            live = loop.get_state()
            return bool(
                session.game_loop is loop and session.ending_review is self
                and not session.retired and loop.is_game_over() and saved.is_game_over()
                and game.ending.final_state.get("_ending_source") == self.signature
                and ending_signature(saved, session.language) == self.signature
                and live is not None and ending_signature(live, session.language) == self.signature
            )

    def _evaluate(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, evaluator: EndingEvaluator,
    ) -> dict[str, Any]:
        language = session.language
        with loop._daily_mutation_lock:
            source = loop.get_state()
            player = source.model_copy(deep=True)
            self.signature = ending_signature(player, language)

        def current() -> bool:
            return (
                session.ending_review is self and session.retired is not True
                and session.game_loop is loop and loop.get_state() is source
                and session.language == language and loop.is_game_over()
            )

        def guard(transaction: Session) -> bool:
            saved = _saved_state(transaction, self.game_id)
            return (
                current() and saved.is_game_over()
                and self.signature == ending_signature(saved, language)
                and self.signature == ending_signature(source, language)
            )

        with loop._daily_mutation_lock:
            if not current():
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
            self.result = await asyncio.to_thread(self._evaluate, session, loop, db, evaluator)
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
