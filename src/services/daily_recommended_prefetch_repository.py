"""Database ownership and fencing for recommended daily prefetch jobs."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Optional, cast
from uuid import uuid4

from sqlalchemy import case, or_
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from src.database.models import DailyRecommendedPrefetch, Game


LEASE_DURATION = timedelta(minutes=5)
TERMINAL_STATUSES = {"failed", "invalidated", "consumed"}
_enqueue_lock = threading.Lock()
_SourceGuard = Callable[[Optional[Game]], bool]


def prefetch_source_hash(fingerprint: str) -> Optional[str]:
    """New fingerprints consist of the source and full-state SHA-256 digests."""
    return fingerprint[:64] if len(fingerprint) == 128 else None


def same_prefetch_source(task: DailyRecommendedPrefetch, fingerprint: str) -> bool:
    source = prefetch_source_hash(fingerprint)
    if source is None:
        # Callers using the legacy opaque key only provide branch identity.
        return True
    stored = str(task.state_fingerprint)
    if prefetch_source_hash(stored) == source:
        return True
    # With an old row we can only prove compatibility before settlement,
    # while the entire pre-choice state is still available for comparison.
    return task.status in {"story_ready", "ready"} and stored == fingerprint[64:]


class DailyRecommendedPrefetchRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def enqueue(
        self,
        *,
        game_id: int,
        user_id: Optional[int],
        event_id: str,
        revision: int,
        day_index: int,
        option_index: int,
        state_fingerprint: str,
        voice_id: Optional[str] = None,
        voice_speed: Optional[float] = None,
        source_guard: Optional[_SourceGuard] = None,
    ) -> DailyRecommendedPrefetch:
        # The schema intentionally keeps its legacy fingerprint unique index.
        # Serialize the identity lookup and insert in-process so two callers
        # with different drifted fingerprints still converge on one task.
        with _enqueue_lock:
            return self._enqueue_unlocked(
                game_id=game_id,
                user_id=user_id,
                event_id=event_id,
                revision=revision,
                day_index=day_index,
                option_index=option_index,
                state_fingerprint=state_fingerprint,
                voice_id=voice_id,
                voice_speed=voice_speed,
                source_guard=source_guard,
            )

    def _lock_enqueue_source(self, game_id: int, source_guard: Optional[_SourceGuard]) -> None:
        from src.database.state_repository import StateRepository, StaleGameState

        # A queued reader can predate the latest settings PATCH or story save.
        # SQLite ignores FOR UPDATE, so take the same writer lock as those paths.
        game = StateRepository._lock_game_for_projection_merge(self.db, game_id)
        if source_guard is not None and not source_guard(game):
            raise StaleGameState("stale_prefetch_source")

    def _enqueue_unlocked(
        self,
        *,
        game_id: int,
        user_id: Optional[int],
        event_id: str,
        revision: int,
        day_index: int,
        option_index: int,
        state_fingerprint: str,
        voice_id: Optional[str],
        voice_speed: Optional[float],
        source_guard: Optional[_SourceGuard],
    ) -> DailyRecommendedPrefetch:
        self._lock_enqueue_source(game_id, source_guard)
        existing = self.find_active_by_identity(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
            day_index=day_index,
            option_index=option_index,
        )
        if existing is not None:
            if same_prefetch_source(existing, state_fingerprint):
                return existing
            self.invalidate_task(int(existing.prefetch_id), error_code="source_mismatch")
        terminal = self.find_valid(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
            day_index=day_index,
            option_index=option_index,
            state_fingerprint=state_fingerprint,
        )
        if terminal is not None and terminal.status in TERMINAL_STATUSES:
            return self._requeue_terminal(
                terminal,
                voice_id=voice_id,
                voice_speed=voice_speed,
            )
        task = DailyRecommendedPrefetch(
            game_id=game_id,
            user_id=user_id,
            event_id=event_id,
            revision=revision,
            day_index=day_index,
            option_index=option_index,
            state_fingerprint=state_fingerprint,
            status="queued",
            voice_id=voice_id,
            voice_speed=voice_speed,
        )
        self.db.add(task)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            # The rollback released the game lock before this retry.
            self._lock_enqueue_source(game_id, source_guard)
            existing = self.find_active_by_identity(
                game_id=game_id,
                event_id=event_id,
                revision=revision,
                day_index=day_index,
                option_index=option_index,
            )
            if existing is not None and same_prefetch_source(existing, state_fingerprint):
                return existing
            terminal = self.find_valid(
                game_id=game_id,
                event_id=event_id,
                revision=revision,
                day_index=day_index,
                option_index=option_index,
                state_fingerprint=state_fingerprint,
            )
            if terminal is None or terminal.status not in TERMINAL_STATUSES:
                raise
            return self._requeue_terminal(
                terminal,
                voice_id=voice_id,
                voice_speed=voice_speed,
            )
        return task

    def _requeue_terminal(
        self,
        task: DailyRecommendedPrefetch,
        *,
        voice_id: Optional[str],
        voice_speed: Optional[float],
    ) -> DailyRecommendedPrefetch:
        """Reuse a terminal row when the legacy fingerprint index blocks insert."""

        setattr(task, "status", "queued")
        setattr(task, "next_event_json", None)
        setattr(task, "tts_job_id", None)
        setattr(task, "voice_id", voice_id)
        setattr(task, "voice_speed", voice_speed)
        setattr(task, "demanded", False)
        setattr(task, "lease_token", None)
        setattr(task, "lease_expires_at", None)
        setattr(task, "error_code", None)
        setattr(task, "error_message", None)
        setattr(task, "consumed_at", None)
        setattr(task, "updated_at", datetime.utcnow())
        self.db.flush()
        return task

    def invalidate_task(
        self,
        prefetch_id: int,
        *,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> bool:
        """Fence one malformed or otherwise unusable task without broad invalidation."""

        values: dict[Any, Any] = {
            DailyRecommendedPrefetch.status: "invalidated",
            DailyRecommendedPrefetch.lease_token: None,
            DailyRecommendedPrefetch.lease_expires_at: None,
            DailyRecommendedPrefetch.updated_at: datetime.utcnow(),
        }
        if error_code is not None:
            values[DailyRecommendedPrefetch.error_code] = error_code
        if error_message is not None:
            values[DailyRecommendedPrefetch.error_message] = error_message[:1000]
        updated = (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.prefetch_id == prefetch_id,
                DailyRecommendedPrefetch.status.notin_(TERMINAL_STATUSES),
            )
            .update(values, synchronize_session=False)
        )
        self.db.flush()
        self.db.expire_all()
        return updated == 1

    def find_valid(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        option_index: int,
        state_fingerprint: str,
        user_id: Optional[int] = None,
        day_index: Optional[int] = None,
    ) -> Optional[DailyRecommendedPrefetch]:
        query = self.db.query(DailyRecommendedPrefetch).filter(
            DailyRecommendedPrefetch.game_id == game_id,
            DailyRecommendedPrefetch.event_id == event_id,
            DailyRecommendedPrefetch.revision == revision,
            DailyRecommendedPrefetch.option_index == option_index,
            DailyRecommendedPrefetch.state_fingerprint == state_fingerprint,
        )
        if user_id is not None:
            query = query.filter(DailyRecommendedPrefetch.user_id == user_id)
        if day_index is not None:
            query = query.filter(DailyRecommendedPrefetch.day_index == day_index)
        return query.one_or_none()

    def find_active_by_identity(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        day_index: int,
        option_index: int,
    ) -> Optional[DailyRecommendedPrefetch]:
        """Find a candidate by branch. Callers also check its story and options."""

        status_priority = case(
            (DailyRecommendedPrefetch.status == "ready", 0),
            (DailyRecommendedPrefetch.status == "story_ready", 1),
            (DailyRecommendedPrefetch.status == "processing", 2),
            (DailyRecommendedPrefetch.status == "queued", 3),
            else_=4,
        )
        return (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.game_id == game_id,
                DailyRecommendedPrefetch.event_id == event_id,
                DailyRecommendedPrefetch.revision == revision,
                DailyRecommendedPrefetch.day_index == day_index,
                DailyRecommendedPrefetch.option_index == option_index,
                DailyRecommendedPrefetch.status.notin_(TERMINAL_STATUSES),
            )
            .order_by(status_priority, DailyRecommendedPrefetch.prefetch_id.desc())
            .first()
        )

    def find_demanded_after_choice(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        option_index: int,
        day_index: int,
    ) -> Optional[DailyRecommendedPrefetch]:
        """Find the durable speculative job joined by a committed daily choice."""

        return (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.game_id == game_id,
                DailyRecommendedPrefetch.event_id == event_id,
                DailyRecommendedPrefetch.revision == revision,
                DailyRecommendedPrefetch.option_index == option_index,
                DailyRecommendedPrefetch.day_index == day_index,
                DailyRecommendedPrefetch.demanded.is_(True),
            )
            .order_by(DailyRecommendedPrefetch.prefetch_id.desc())
            .first()
        )

    def claim(self, prefetch_id: int) -> Optional[str]:
        now = datetime.utcnow()
        token = uuid4().hex
        updated = (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.prefetch_id == prefetch_id,
                or_(
                    DailyRecommendedPrefetch.status == "queued",
                    cast(
                        ColumnElement[bool],
                        (
                            (DailyRecommendedPrefetch.status == "processing")
                            & or_(
                                DailyRecommendedPrefetch.lease_expires_at.is_(None),
                                DailyRecommendedPrefetch.lease_expires_at < now,
                            )
                        ),
                    ),
                ),
            )
            .update(
                {
                    DailyRecommendedPrefetch.status: "processing",
                    DailyRecommendedPrefetch.lease_token: token,
                    DailyRecommendedPrefetch.lease_expires_at: now + LEASE_DURATION,
                    DailyRecommendedPrefetch.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        return token if updated == 1 else None

    def mark_story_ready(
        self, prefetch_id: int, lease_token: str, next_event_json: dict[str, Any]
    ) -> bool:
        updated = (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.prefetch_id == prefetch_id,
                DailyRecommendedPrefetch.status == "processing",
                DailyRecommendedPrefetch.lease_token == lease_token,
            )
            .update(
                {
                    DailyRecommendedPrefetch.status: "story_ready",
                    DailyRecommendedPrefetch.next_event_json: next_event_json,
                    DailyRecommendedPrefetch.lease_token: None,
                    DailyRecommendedPrefetch.lease_expires_at: None,
                    DailyRecommendedPrefetch.updated_at: datetime.utcnow(),
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        return updated == 1

    def mark_failed(self, prefetch_id: int, lease_token: str, error: Exception) -> bool:
        updated = (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.prefetch_id == prefetch_id,
                DailyRecommendedPrefetch.lease_token == lease_token,
            )
            .update(
                {
                    DailyRecommendedPrefetch.status: "failed",
                    DailyRecommendedPrefetch.error_code: "prefetch_generation_failed",
                    DailyRecommendedPrefetch.error_message: str(error)[:1000],
                    DailyRecommendedPrefetch.lease_token: None,
                    DailyRecommendedPrefetch.lease_expires_at: None,
                    DailyRecommendedPrefetch.updated_at: datetime.utcnow(),
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        return updated == 1

    def attach_tts(
        self,
        prefetch_id: int,
        *,
        job_id: int,
        voice_id: str,
        speed: float,
        ready: bool,
    ) -> bool:
        task = self.db.get(DailyRecommendedPrefetch, prefetch_id)
        if task is None or task.status in {"failed", "invalidated"}:
            return False
        setattr(task, "tts_job_id", job_id)
        setattr(task, "voice_id", voice_id)
        setattr(task, "voice_speed", speed)
        if ready and task.status == "story_ready":
            setattr(task, "status", "ready")
        self.db.flush()
        return True

    def consume_if_ready(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        day_index: int,
        option_index: int,
        state_fingerprint: str,
    ) -> Optional[DailyRecommendedPrefetch]:
        task = self.find_active_by_identity(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
            day_index=day_index,
            option_index=option_index,
        )
        if task is None or task.status not in {"story_ready", "ready"}:
            return None
        setattr(task, "status", "consumed")
        setattr(task, "demanded", True)
        setattr(task, "consumed_at", datetime.utcnow())
        self.db.flush()
        return task

    def consume_task(self, prefetch_id: int) -> bool:
        consumed_at = datetime.utcnow()
        updated = (
            self.db.query(DailyRecommendedPrefetch)
            .filter(
                DailyRecommendedPrefetch.prefetch_id == prefetch_id,
                DailyRecommendedPrefetch.status.in_({"story_ready", "ready"}),
            )
            .update(
                {
                    DailyRecommendedPrefetch.status: "consumed",
                    DailyRecommendedPrefetch.demanded: True,
                    DailyRecommendedPrefetch.consumed_at: consumed_at,
                    DailyRecommendedPrefetch.updated_at: consumed_at,
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        return updated == 1

    def mark_demanded(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        day_index: int,
        option_index: int,
        state_fingerprint: str,
    ) -> Optional[DailyRecommendedPrefetch]:
        task = self.find_active_by_identity(
            game_id=game_id,
            event_id=event_id,
            revision=revision,
            day_index=day_index,
            option_index=option_index,
        )
        if task is not None:
            setattr(task, "demanded", True)
            self.db.flush()
        return task

    def invalidate_event(
        self,
        *,
        game_id: int,
        event_id: str,
        revision: int,
        selected_option_index: Optional[int] = None,
    ) -> int:
        query = self.db.query(DailyRecommendedPrefetch).filter(
            DailyRecommendedPrefetch.game_id == game_id,
            DailyRecommendedPrefetch.event_id == event_id,
            DailyRecommendedPrefetch.revision == revision,
            DailyRecommendedPrefetch.status.notin_(TERMINAL_STATUSES),
        )
        if selected_option_index is not None:
            query = query.filter(
                DailyRecommendedPrefetch.option_index != selected_option_index
            )
        return self._invalidate(query)

    def invalidate_game(self, game_id: int) -> int:
        """Cancel all outstanding leases in the transaction that switches branches."""
        return self._invalidate(
            self.db.query(DailyRecommendedPrefetch).filter(
                DailyRecommendedPrefetch.game_id == game_id,
                DailyRecommendedPrefetch.status.notin_(TERMINAL_STATUSES),
            )
        )

    def _invalidate(self, query: Query[DailyRecommendedPrefetch]) -> int:
        updated = query.update(
            {
                DailyRecommendedPrefetch.status: "invalidated",
                DailyRecommendedPrefetch.lease_token: None,
                DailyRecommendedPrefetch.lease_expires_at: None,
                DailyRecommendedPrefetch.updated_at: datetime.utcnow(),
            },
            synchronize_session=False,
        )
        self.db.flush()
        self.db.expire_all()
        return int(updated)
