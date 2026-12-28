"""Keep a bounded, game-owned record of explicitly identified regeneration requests."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event, Thread
from typing import Any, Callable, Iterator, Optional, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.database.models import Game, RegenerationReceipt, SessionLocal
from src.database.state_repository import StaleGameState, StateRepository, latest_snapshot_branch
from src.game.daily_enrichment import settled_record_identity
from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline
from src.game.state import PlayerState
from src.observability.request_context import resolve_operation_id

MAX_RECEIPTS = 64
_LEASE = timedelta(minutes=15)
logger = logging.getLogger(__name__)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def regeneration_digest(raw: Optional[str], game_id: int, user_id: Optional[int]) -> Optional[str]:
    # Request IDs identify HTTP attempts, not user actions. Never use the
    # middleware's generated fallback when a legacy client supplied no key.
    if not raw:
        return None
    return _digest((game_id, user_id, resolve_operation_id(raw)))


def _chapter_digest(state: PlayerState) -> str:
    slot = (
        normalize_daily_timeline(state.timeline or {})
        if is_daily_timeline(state)
        else (state.week, state.current_round, state.last_round_full_story)
    )
    # Metadata may be enriched between commit and retry. A different chosen
    # branch with the same event identifier and revision is still a conflict.
    return _digest(
        (
            # Older writers can confirm a restore without invalidating receipts.
            # Keep the original digest for games that have never been rewound.
            (state.save_branch, slot) if state.save_branch else slot,
            state.current_event_data,
            *(
                [settled_record_identity(row) if isinstance(row, dict) else row for row in history]
                for history in (state.day_history, state.round_history)
            ),
        )
    )


def reserve_or_replay(
    game_id: int, user_id: Optional[int], digest: str, *, expected_branch: Optional[str] = None,
    require_owner: Optional[Callable[[], None]] = None,
) -> Optional[int]:
    """Reserve before provider I/O. Another process cannot claim the same operation."""
    with SessionLocal.begin() as db:
        game = StateRepository._lock_game_for_projection_merge(db, game_id)
        if game is None or game.user_id != user_id:
            raise StaleGameState("stale_regeneration")
        # A pending preview retires the owner without changing the saved branch.
        # Never wait for the game mutex here: confirmation takes it before writing.
        if require_owner is not None:
            require_owner()
        # Admission can precede dispatch by an arbitrary time. Use the same
        # transaction as the reservation so a rewind cannot slip between them.
        branch = latest_snapshot_branch(db, game_id)
        if branch is None:
            initial = cast(Optional[dict[str, Any]], game.initial_state)
            branch = (initial or {}).get("save_branch") or "original"
        if branch != (expected_branch or "original"):
            raise StaleGameState("stale_save_branch")
        rows = list(
            db.scalars(
                select(RegenerationReceipt)
                .filter_by(game_id=game_id)
                .order_by(RegenerationReceipt.receipt_id)
                .with_for_update()
            )
        )
        now = datetime.utcnow()
        for row in rows:
            if row.operation_digest == digest:
                if row.pending_until or not row.result_digest:
                    raise StaleGameState("stale_regeneration")
                return None
        if len(rows) >= MAX_RECEIPTS:
            # Failed attempts may age out, but neither a live reservation nor
            # the last delivered version can be displaced by those failures.
            oldest = next(
                (
                    row
                    for row in rows
                    if not row.result_digest and (not row.pending_until or row.pending_until <= now)
                ),
                None,
            )
            if oldest is None:
                raise StaleGameState("regeneration_limit")
            db.delete(oldest)
        receipt = RegenerationReceipt(
            game_id=game_id, operation_digest=digest, pending_until=now + _LEASE
        )
        db.add(receipt)
        db.flush()
        if require_owner is not None:
            require_owner()
        return receipt.receipt_id


@contextmanager
def keep_reservation(receipt_id: int, *, interval: float = 120) -> Iterator[None]:
    """Keep slow requests pinned. A crashed process stops renewing its own row."""
    stopped = Event()

    def renew() -> None:
        while not stopped.wait(interval):
            try:
                now = datetime.utcnow()
                with SessionLocal.begin() as db:
                    updated = (
                        db.query(RegenerationReceipt)
                        .filter(
                            RegenerationReceipt.receipt_id == receipt_id,
                            RegenerationReceipt.pending_until > now,
                        )
                        .update({"pending_until": now + _LEASE})
                    )
                    if not updated:
                        return
            except Exception as exc:
                logger.warning(
                    "Regeneration lease renewal failed error_type=%s", type(exc).__name__
                )

    heartbeat = Thread(target=renew, name="regeneration-lease", daemon=True)
    heartbeat.start()
    try:
        yield
    finally:
        stopped.set()
        heartbeat.join(timeout=0.1)


def supersede_receipt(db: Session, game_id: int) -> None:
    # A rewind can recreate the same event, revision and wording. The earlier
    # action must stay superseded even when those data match byte for byte.
    db.query(RegenerationReceipt).filter_by(game_id=game_id).filter(
        RegenerationReceipt.result_digest.is_not(None)
    ).update({"result_digest": None})


def publish_receipt(db: Session, game_id: int, receipt_id: int, state: PlayerState) -> None:
    """Run inside the same guarded transaction as the final story snapshot."""
    row = db.get(RegenerationReceipt, receipt_id, with_for_update=True)
    if (
        row is None
        or row.game_id != game_id
        or not row.pending_until
        or row.pending_until <= datetime.utcnow()
    ):
        raise StaleGameState("stale_regeneration")
    supersede_receipt(db, game_id)
    row.result_digest = _chapter_digest(state)
    row.pending_until = None


def release_unstarted_receipt(game_id: int, receipt_id: int) -> None:
    """A preview won after reservation commit but before the producer took the game lock."""
    with SessionLocal.begin() as db:
        db.query(RegenerationReceipt).filter(
            RegenerationReceipt.game_id == game_id,
            RegenerationReceipt.receipt_id == receipt_id,
            RegenerationReceipt.pending_until.is_not(None),
            RegenerationReceipt.result_digest.is_(None),
        ).delete()


def fail_receipt(receipt_id: int) -> None:
    """Keep failed operations as non-replayable tombstones, never undo a commit."""
    with SessionLocal.begin() as db:
        db.query(RegenerationReceipt).filter(
            RegenerationReceipt.receipt_id == receipt_id,
            RegenerationReceipt.pending_until.is_not(None),
        ).update({"pending_until": None})


def require_receipt(
    db: Session, game_id: int, user_id: Optional[int], digest: str, state: PlayerState
) -> None:
    saved = db.scalar(
        select(RegenerationReceipt.result_digest)
        .join(Game, Game.game_id == RegenerationReceipt.game_id)
        .where(
            Game.game_id == game_id,
            Game.user_id == user_id,
            RegenerationReceipt.operation_digest == digest,
            RegenerationReceipt.pending_until.is_(None),
        )
    )
    if not saved or saved != _chapter_digest(state):
        raise StaleGameState("stale_regeneration")
