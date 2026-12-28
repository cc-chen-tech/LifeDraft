"""Bounded per-save checkpoints. Never keep a DB session open across AI calls."""

import logging
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from src.database.models import Game, LifeSummaryMemo, SessionLocal

logger = logging.getLogger(__name__)
_MAX_MEMOS = 512


def read_summary(game_id: int, user_id: int, digest: str) -> Optional[str]:
    try:
        with SessionLocal() as db:
            return db.scalar(
                select(LifeSummaryMemo.summary)
                .join(Game)
                .where(
                    Game.game_id == game_id,
                    Game.user_id == user_id,
                    LifeSummaryMemo.digest == digest,
                )
            )
    except SQLAlchemyError as exc:
        logger.warning("Life summary cache unavailable (%s)", type(exc).__name__)
        return None


def remember_summary(game_id: int, user_id: int, digest: str, summary: str) -> None:
    try:
        with SessionLocal.begin() as db:
            if not db.scalar(
                select(Game.game_id).where(Game.game_id == game_id, Game.user_id == user_id)
            ):
                return
            db.merge(LifeSummaryMemo(game_id=game_id, digest=digest, summary=summary))
    except SQLAlchemyError as exc:
        # A concurrent delete, duplicate writer or busy cache must not discard a valid result.
        logger.warning("Could not checkpoint life summary (%s)", type(exc).__name__)


def prune_summaries(game_id: int, user_id: int, active: set[str]) -> None:
    """Evict only after the reduction, never a sibling it has yet to read."""
    try:
        with SessionLocal.begin() as db:
            oldest = db.scalars(
                select(LifeSummaryMemo.digest)
                .join(Game)
                .where(Game.game_id == game_id, Game.user_id == user_id)
                .order_by(LifeSummaryMemo.created_at.desc(), LifeSummaryMemo.digest)
                .offset(_MAX_MEMOS)
            )
            expired = [key for key in oldest if key not in active]
            for offset in range(0, len(expired), 400):
                db.execute(
                    delete(LifeSummaryMemo).where(
                        LifeSummaryMemo.game_id == game_id,
                        LifeSummaryMemo.digest.in_(expired[offset : offset + 400]),
                    )
                )
    except SQLAlchemyError as exc:
        logger.warning("Life summary cache pruning deferred (%s)", type(exc).__name__)
