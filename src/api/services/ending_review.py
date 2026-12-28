"""Coordinate one final review per save without blocking the API during model I/O."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy.orm import Session

from src.api.services.generation_snapshot import _saved_state
from src.api.services.life_summary_source import SaveVersion, discard_stale_session, save_version
from src.database.db import GameDatabase
from src.database.life_summary_repository import prune_summaries
from src.database.models import SessionLocal
from src.database.state_repository import StaleGameState
from src.game.ending_history import archived_text, ending_parts, review_history, weekly_rewards
from src.game.endings import EndingEvaluator
from src.game.state import PlayerState
from src.services.life_summary import LifeSummaryJob, SummaryReduction, fingerprint, summary_step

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
    """Derived characters, collections and artwork can settle after the last choice."""
    timeline = player.timeline or {}
    history = review_history(player)
    return fingerprint(
        "ending-v2", language, player.save_branch, timeline.get("start_date"),
        timeline.get("day_index"), player.week, player.age, player.character_settings,
        player.energy, player.mood, player.knowledge,
        history, weekly_rewards(player), archived_text(player, history),
    )


@dataclass
class EndingReview(LifeSummaryJob):
    error_status: int = 503
    checked_head: Optional[SaveVersion] = None

    def discard_if_stale(self, session: GameLoopSession, loop: Any) -> None:
        if session.ending_review is not self:
            return
        language = session.language

        def matches(player: PlayerState) -> bool:
            return player.is_game_over() and ending_signature(player, language) == self.signature

        discard_stale_session(session, loop, matches)

    def _verified(self, transaction: Session, language: str) -> PlayerState:
        head = save_version(transaction, self.game_id, self.user_id)
        saved = _saved_state(transaction, self.game_id)
        if not saved.is_game_over() or ending_signature(saved, language) != self.signature:
            raise StaleGameState("stale_ending")
        self.checked_head = head
        return saved

    def _read_or_publish(
        self, session: GameLoopSession, loop: Any, db: GameDatabase,
        candidate: Optional[dict[str, Any]] = None, *, poll: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Check both branches and rebuild the card from the latest same-story save."""
        def project(transaction: Session, text: Optional[str]) -> Optional[dict[str, Any]]:
            live = loop.get_state()
            if (
                session.game_loop is not loop or session.ending_review is not self
                or session.retired is True or not loop.is_game_over() or live is None
                or ending_signature(live, session.language) != self.signature
            ):
                raise StaleGameState("stale_ending")
            saved = self._verified(transaction, session.language)
            if text is None:
                return None
            return EndingEvaluator().evaluate_ending(
                _restored_player(saved), session.language, summary=text,
            )

        with loop._daily_mutation_lock:
            if poll:
                return db.ending_for(self.game_id, self.user_id, self.signature, project, read_only=True)
            return db.ending_for(self.game_id, self.user_id, self.signature, project, candidate)

    def saved_result(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, poll: bool,
    ) -> Optional[dict[str, Any]]:
        try:
            return self._read_or_publish(session, loop, db, poll=poll)
        except StaleGameState:
            self.discard_if_stale(session, loop)
            return None

    async def _evaluate(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, evaluator: EndingEvaluator,
    ) -> dict[str, Any]:
        language = session.language
        source = loop.get_state()

        def snapshot() -> PlayerState:
            with loop._daily_mutation_lock:
                if source is None or loop.get_state() is not source:
                    raise StaleGameState("stale_ending")
                player: PlayerState = source.model_copy(deep=True)
            signature = ending_signature(player, language)
            if self.signature != signature:
                self.checkpoints.clear()
            self.signature = signature
            return player

        def current() -> bool:
            if (
                session.ending_review is not self or session.retired is True
                or session.game_loop is not loop or loop.get_state() is not source
                or session.language != language or not loop.is_game_over()
            ):
                raise StaleGameState("stale_ending")
            # Do not reload a large archive between every pair of requests.
            if self.checked_head is not None:
                with SessionLocal() as transaction:
                    if save_version(transaction, self.game_id, self.user_id) != self.checked_head:
                        self._verified(transaction, language)
            return True

        player = await summary_step(snapshot)
        cached = await summary_step(self._read_or_publish, session, loop, db)
        if cached is not None:
            return cached
        evaluator.current = current
        parts = await summary_step(ending_parts, player)
        if parts:
            evaluator.material = await SummaryReduction(parts).prepare(
                self, evaluator.ai_generator, current, language,
            )

        def complete() -> dict[str, Any]:
            current()
            result = evaluator.evaluate_ending(player, language)
            current()
            if evaluator.ai_generator is not None and not evaluator.generated:
                raise ValueError("incomplete_ending")
            saved = self._read_or_publish(session, loop, db, result)
            if saved is None:
                raise StaleGameState("stale_ending")
            return saved

        return await summary_step(complete)

    async def generate(
        self, session: GameLoopSession, loop: Any, db: GameDatabase, evaluator: EndingEvaluator,
    ) -> None:
        try:
            self.result = await self._evaluate(session, loop, db, evaluator)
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
