"""Durable, revision-fenced storage for daily world projection jobs."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol, Union

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.database.models import (
    DailyWorldProjection,
    DailyWorldProjectionAttempt,
    DailyWorldProjectionRepairAudit,
    Game,
)

if TYPE_CHECKING:
    from src.game.world_projection_schema import WorldProjectionPayload


logger = logging.getLogger(__name__)

LEASE_DURATION = timedelta(minutes=5)
CLAIMABLE_STATUSES = ("pending", "failed_retryable")
READY_STATUSES = ("ready", "ready_no_change")
REPROCESSABLE_STATUSES = (
    CLAIMABLE_STATUSES + ("running",) + READY_STATUSES + ("degraded_unknown",)
)


class JsonModel(Protocol):
    """A typed model that can produce JSON-ready persistence data."""

    def model_dump(self, *, mode: str) -> Any:
        """Return JSON-ready model data for durable projection storage."""
        ...


CoverageInput = Union[Mapping[str, Any], JsonModel]


@dataclass(frozen=True)
class ProjectionIdentity:
    """Stable identity and ordering metadata for one accepted daily event."""

    game_id: int
    event_id: str
    revision: int
    day_index: int
    story_date: Optional[str] = None


class ProjectionSourceHashConflict(RuntimeError):
    """A caller attempted to ensure an identity with a stale source hash."""

    def __init__(
        self,
        identity: ProjectionIdentity,
        existing_source_hash: str,
        requested_source_hash: str,
    ) -> None:
        super().__init__(
            "daily_world_projection_source_hash_conflict "
            f"game_id={identity.game_id} event_id={identity.event_id} "
            f"revision={identity.revision}"
        )
        self.identity = identity
        self.existing_source_hash = existing_source_hash
        self.requested_source_hash = requested_source_hash


class AttemptReservationStatus(str, Enum):
    """The only outcomes of an atomic provider-call slot reservation."""

    RESERVED = "reserved"
    DAILY_CAP = "daily_cap"
    FENCED = "fenced"


@dataclass(frozen=True)
class AttemptReservation:
    """A durable reservation result, including the post-reservation count."""

    status: AttemptReservationStatus
    attempt_id: Optional[int] = None
    attempt_count: Optional[int] = None


class DailyWorldProjectionRepository:
    """Use compare-and-set updates so stale workers cannot publish projections."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def ensure_projection(
        self, identity: ProjectionIdentity, source_hash: str
    ) -> DailyWorldProjection:
        existing = self._find_identity(identity)
        if existing is not None:
            return self._ensure_matching_source(existing, identity, source_hash)

        task = DailyWorldProjection(
            game_id=identity.game_id,
            event_id=identity.event_id,
            revision=identity.revision,
            day_index=identity.day_index,
            story_date=identity.story_date,
            source_hash=source_hash,
            status="pending",
            next_attempt_at=datetime.utcnow(),
        )
        try:
            with self.db.begin_nested():
                self.db.add(task)
                self.db.flush()
        except IntegrityError:
            existing = self._find_identity(identity)
            if existing is None:
                raise
            return self._ensure_matching_source(existing, identity, source_hash)
        return task

    def reactivate_superseded_projection(
        self,
        identity: ProjectionIdentity,
        source_hash: str,
        *,
        repair_audit_id: int,
        selected_option_index: int,
    ) -> Optional[DailyWorldProjection]:
        """CAS-reset one exact restored repair row without weakening ensure()."""

        if not self._repair_authority_matches(
            identity,
            source_hash,
            repair_audit_id=repair_audit_id,
            selected_option_index=selected_option_index,
        ):
            return None
        now = datetime.utcnow()
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id == identity.game_id,
                DailyWorldProjection.event_id == identity.event_id,
                DailyWorldProjection.revision == identity.revision,
                DailyWorldProjection.day_index == identity.day_index,
                DailyWorldProjection.story_date == identity.story_date,
                DailyWorldProjection.source_hash == source_hash,
                DailyWorldProjection.status == "superseded",
            )
            .update(
                {
                    DailyWorldProjection.status: "pending",
                    DailyWorldProjection.story_patch_json: None,
                    DailyWorldProjection.option_patches_json: None,
                    DailyWorldProjection.coverage_json: None,
                    DailyWorldProjection.attempt_count: 0,
                    DailyWorldProjection.next_attempt_at: now,
                    DailyWorldProjection.lease_owner: None,
                    DailyWorldProjection.lease_expires_at: None,
                    DailyWorldProjection.error_code: None,
                    DailyWorldProjection.applied_at: None,
                    DailyWorldProjection.repair_audit_id: repair_audit_id,
                    DailyWorldProjection.repair_selected_option_index: (
                        selected_option_index
                    ),
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        if updated != 1:
            return None
        return self._find_identity(identity)

    def bind_repair_authority(
        self,
        identity: ProjectionIdentity,
        source_hash: str,
        *,
        repair_audit_id: int,
        selected_option_index: int,
    ) -> Optional[DailyWorldProjection]:
        """Bind a committed repair audit to one exact non-restored projection row."""

        if not self._repair_authority_matches(
            identity,
            source_hash,
            repair_audit_id=repair_audit_id,
            selected_option_index=selected_option_index,
        ):
            return None
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id == identity.game_id,
                DailyWorldProjection.event_id == identity.event_id,
                DailyWorldProjection.revision == identity.revision,
                DailyWorldProjection.day_index == identity.day_index,
                DailyWorldProjection.story_date == identity.story_date,
                DailyWorldProjection.source_hash == source_hash,
                DailyWorldProjection.status != "superseded",
                or_(
                    DailyWorldProjection.repair_audit_id.is_(None),
                    DailyWorldProjection.repair_audit_id == repair_audit_id,
                ),
            )
            .update(
                {
                    DailyWorldProjection.repair_audit_id: repair_audit_id,
                    DailyWorldProjection.repair_selected_option_index: (
                        selected_option_index
                    ),
                    DailyWorldProjection.updated_at: datetime.utcnow(),
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        if updated != 1:
            return None
        return self._find_identity(identity)

    def _repair_authority_matches(
        self,
        identity: ProjectionIdentity,
        source_hash: str,
        *,
        repair_audit_id: int,
        selected_option_index: int,
    ) -> bool:
        """Validate a one-time DB scope binding without reading the backup file."""

        if (
            isinstance(repair_audit_id, bool)
            or not isinstance(repair_audit_id, int)
            or repair_audit_id < 1
            or isinstance(selected_option_index, bool)
            or not isinstance(selected_option_index, int)
            or selected_option_index < 0
        ):
            raise ValueError("repair_projection_authority_invalid")
        audit = self.db.get(DailyWorldProjectionRepairAudit, repair_audit_id)
        if (
            audit is None
            or int(audit.game_id) != identity.game_id
            or audit.status != "backed_up"
        ):
            return False
        # Local import avoids a module cycle: repair orchestration imports this
        # repository, while the strict parser is shared with finalization/restore.
        from src.services.daily_world_projection_repair import (
            audit_rebuild_identities,
        )

        requested = (
            identity.event_id,
            identity.revision,
            identity.day_index,
            source_hash,
            selected_option_index,
        )
        return requested in {
            item.projection_key for item in audit_rebuild_identities(audit.detail_json)
        }

    def claim_due(
        self, now: datetime, worker_id: str, limit: int
    ) -> list[DailyWorldProjection]:
        if limit <= 0:
            return []
        candidates = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id.in_(self.db.query(Game.game_id)),
                or_(
                    and_(
                        DailyWorldProjection.status.in_(CLAIMABLE_STATUSES),
                        DailyWorldProjection.next_attempt_at <= now,
                    ),
                    and_(
                        DailyWorldProjection.status == "running",
                        DailyWorldProjection.lease_expires_at.is_not(None),
                        DailyWorldProjection.lease_expires_at <= now,
                    ),
                )
            )
            .order_by(
                DailyWorldProjection.next_attempt_at,
                DailyWorldProjection.day_index,
                DailyWorldProjection.projection_id,
            )
            .limit(limit)
            .all()
        )
        claimed_ids: list[int] = []
        for candidate in candidates:
            updated = (
                self.db.query(DailyWorldProjection)
                .filter(
                    DailyWorldProjection.projection_id == candidate.projection_id,
                    DailyWorldProjection.source_hash == candidate.source_hash,
                    or_(
                        and_(
                            DailyWorldProjection.status.in_(CLAIMABLE_STATUSES),
                            DailyWorldProjection.next_attempt_at <= now,
                        ),
                        and_(
                            DailyWorldProjection.status == "running",
                            DailyWorldProjection.lease_expires_at.is_not(None),
                            DailyWorldProjection.lease_expires_at <= now,
                        ),
                    ),
                )
                .update(
                    {
                        DailyWorldProjection.status: "running",
                        DailyWorldProjection.lease_owner: worker_id,
                        DailyWorldProjection.lease_expires_at: now + LEASE_DURATION,
                        DailyWorldProjection.updated_at: now,
                    },
                    synchronize_session=False,
                )
            )
            if updated == 1:
                claimed_ids.append(int(candidate.projection_id))
            else:
                self._log_fenced("claim_due", int(candidate.projection_id))
        self.db.flush()
        self.db.expire_all()
        return [
            self.db.get(DailyWorldProjection, projection_id)
            for projection_id in claimed_ids
            if self.db.get(DailyWorldProjection, projection_id) is not None
        ]

    def renew_lease(
        self,
        projection_id: int,
        worker_id: str,
        now: datetime,
        lease_until: datetime,
        *,
        source_hash: str,
    ) -> bool:
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > now,
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.lease_expires_at: lease_until,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update("renew_lease", projection_id, updated)

    def release_lease(
        self,
        projection_id: int,
        worker_id: str,
        now: datetime,
        *,
        source_hash: str,
    ) -> bool:
        """Make one generation's running lease immediately reclaimable."""

        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.lease_expires_at: now,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update("release_lease", projection_id, updated)

    def mark_ready(
        self,
        projection_id: int,
        worker_id: str,
        source_hash: str,
        payload: "WorldProjectionPayload",
        no_change: bool,
        *,
        coverage: Optional[CoverageInput] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        data = self._payload_data(payload)
        fence_now = now or datetime.utcnow()
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > fence_now,
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.status: (
                        "ready_no_change" if no_change else "ready"
                    ),
                    DailyWorldProjection.story_patch_json: data.get("story_patch"),
                    DailyWorldProjection.option_patches_json: data.get(
                        "option_patches"
                    ),
                    DailyWorldProjection.coverage_json: self._coverage_data(coverage),
                    DailyWorldProjection.error_code: None,
                    DailyWorldProjection.lease_owner: None,
                    DailyWorldProjection.lease_expires_at: None,
                    DailyWorldProjection.updated_at: fence_now,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update("mark_ready", projection_id, updated)

    def mark_ready_and_finish_attempt(
        self,
        projection_id: int,
        worker_id: str,
        source_hash: str,
        payload: "WorldProjectionPayload",
        no_change: bool,
        *,
        coverage: Optional[CoverageInput],
        attempt_id: int,
        now: datetime,
    ) -> bool:
        """Commit final projection publication and ledger finalization together."""

        published = self.mark_ready(
            projection_id,
            worker_id,
            source_hash,
            payload,
            no_change,
            coverage=coverage,
            now=now,
        )
        self._finish_attempt_update(
            attempt_id,
            "success" if published else "lease_lost",
            None if published else "lease_lost",
            now,
        )
        return published

    def mark_retryable(
        self,
        projection_id: int,
        worker_id: str,
        error_code: str,
        next_attempt_at: datetime,
        *,
        source_hash: str,
        now: Optional[datetime] = None,
    ) -> bool:
        fence_now = now or datetime.utcnow()
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > fence_now,
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.status: "failed_retryable",
                    DailyWorldProjection.error_code: error_code,
                    DailyWorldProjection.next_attempt_at: next_attempt_at,
                    DailyWorldProjection.lease_owner: None,
                    DailyWorldProjection.lease_expires_at: None,
                    DailyWorldProjection.updated_at: fence_now,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update("mark_retryable", projection_id, updated)

    def mark_retryable_and_finish_attempt(
        self,
        projection_id: int,
        worker_id: str,
        error_code: str,
        next_attempt_at: datetime,
        *,
        source_hash: str,
        attempt_id: int,
        outcome: str,
        now: datetime,
    ) -> bool:
        """Commit retry scheduling and provider-ledger finalization together."""

        retried = self.mark_retryable(
            projection_id,
            worker_id,
            error_code,
            next_attempt_at,
            source_hash=source_hash,
            now=now,
        )
        self._finish_attempt_update(
            attempt_id,
            outcome if retried else "lease_lost",
            error_code if retried else "lease_lost",
            now,
        )
        return retried

    def mark_degraded_unknown(
        self,
        projection_id: int,
        worker_id: str,
        error_code: str,
        *,
        source_hash: str,
        now: datetime,
    ) -> bool:
        """Persist a terminal unknown without publishing or advancing state."""

        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > now,
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.status: "degraded_unknown",
                    DailyWorldProjection.error_code: error_code,
                    DailyWorldProjection.next_attempt_at: now,
                    DailyWorldProjection.lease_owner: None,
                    DailyWorldProjection.lease_expires_at: None,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update(
            "mark_degraded_unknown", projection_id, updated
        )

    def mark_degraded_unknown_and_finish_attempt(
        self,
        projection_id: int,
        worker_id: str,
        error_code: str,
        *,
        source_hash: str,
        attempt_id: int,
        now: datetime,
    ) -> bool:
        """Atomically close the terminal projection and provider ledger row."""

        degraded = self.mark_degraded_unknown(
            projection_id,
            worker_id,
            error_code,
            source_hash=source_hash,
            now=now,
        )
        self._finish_attempt_update(
            attempt_id,
            "degraded_unknown" if degraded else "lease_lost",
            error_code if degraded else "lease_lost",
            now,
        )
        return degraded

    def release_lease_and_finish_attempt(
        self,
        projection_id: int,
        worker_id: str,
        source_hash: str,
        now: datetime,
        *,
        attempt_id: int,
        outcome: str,
        error_code: Optional[str],
    ) -> bool:
        """Atomically release a cancelled worker lease and close its ledger row."""

        released = self.release_lease(
            projection_id, worker_id, now, source_hash=source_hash
        )
        self._finish_attempt_update(
            attempt_id,
            outcome if released else "lease_lost",
            error_code if released else "lease_lost",
            now,
        )
        return released

    def record_application_policy(self, row: Any, observed_only: bool) -> None:
        """Pin the effective policy in the materialized state's transaction."""
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == row.projection_id,
                DailyWorldProjection.source_hash == row.source_hash,
                DailyWorldProjection.status.in_(READY_STATUSES),
            )
            .update(
                {
                    DailyWorldProjection.coverage_json: {
                        **row.coverage_json,
                        "applied_observed_only": observed_only,
                    },
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            raise RuntimeError("world_projection_application_fenced")

    def mark_applied(
        self, projection_id: int, source_hash: str, applied_at: datetime
    ) -> bool:
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status.in_(READY_STATUSES),
                DailyWorldProjection.source_hash == source_hash,
            )
            .update(
                {
                    DailyWorldProjection.status: "applied",
                    DailyWorldProjection.applied_at: applied_at,
                    DailyWorldProjection.updated_at: applied_at,
                },
                synchronize_session=False,
            )
        )
        return self._finish_fenced_update("mark_applied", projection_id, updated)

    def supersede(self, game_id: int, event_id: str, before_revision: int) -> int:
        candidates = (
            self.db.query(
                DailyWorldProjection.projection_id,
                DailyWorldProjection.game_id,
                DailyWorldProjection.event_id,
                DailyWorldProjection.revision,
                DailyWorldProjection.source_hash,
            )
            .filter(
                DailyWorldProjection.game_id == game_id,
                DailyWorldProjection.event_id == event_id,
                DailyWorldProjection.revision < before_revision,
                DailyWorldProjection.status != "superseded",
            )
            .all()
        )
        now = datetime.utcnow()
        updated_count = 0
        for candidate in candidates:
            if self._supersede_candidate(candidate, now):
                updated_count += 1
        self.db.flush()
        self.db.expire_all()
        return updated_count

    def _supersede_candidate(self, candidate: Any, now: datetime) -> bool:
        """Follow a bounded source replacement race until the old revision is fenced."""

        expected_hash = candidate.source_hash
        for _ in range(3):
            updated = (
                self.db.query(DailyWorldProjection)
                .filter(
                    DailyWorldProjection.projection_id == candidate.projection_id,
                    DailyWorldProjection.game_id == candidate.game_id,
                    DailyWorldProjection.event_id == candidate.event_id,
                    DailyWorldProjection.revision == candidate.revision,
                    DailyWorldProjection.source_hash == expected_hash,
                    DailyWorldProjection.status != "superseded",
                )
                .update(
                    {
                        DailyWorldProjection.status: "superseded",
                        DailyWorldProjection.lease_owner: None,
                        DailyWorldProjection.lease_expires_at: None,
                        DailyWorldProjection.updated_at: now,
                    },
                    synchronize_session=False,
                )
            )
            self.db.flush()
            self.db.expire_all()
            if updated == 1:
                return True
            current = self.db.get(DailyWorldProjection, candidate.projection_id)
            if (
                current is None
                or current.game_id != candidate.game_id
                or current.event_id != candidate.event_id
                or current.revision != candidate.revision
                or current.status == "superseded"
            ):
                return False
            expected_hash = current.source_hash
        raise RuntimeError(
            "daily_world_projection_supersede_source_conflict "
            f"projection_id={candidate.projection_id}"
        )

    def start_attempt(self, projection_id: int, game_id: int, now: datetime) -> int:
        attempt = DailyWorldProjectionAttempt(
            projection_id=projection_id,
            game_id=game_id,
            started_at=now,
            outcome="running",
        )
        self.db.add(attempt)
        self.db.flush()
        return int(attempt.attempt_id)

    def reserve_attempt_slot(
        self,
        projection_id: int,
        game_id: int,
        day_start: datetime,
        day_end: datetime,
        now: datetime,
        *,
        max_attempts: int,
        worker_id: str,
        source_hash: str,
        lease_until: datetime,
    ) -> AttemptReservation:
        """Atomically reserve one provider-call slot in the caller transaction.

        PostgreSQL locks the owning game row. SQLite has no row-level lock, so
        the no-op game update deliberately obtains its writer lock before the
        count and insert. The service retries transient lock conflicts.
        """

        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        if dialect == "sqlite":
            locked = self.db.query(Game).filter(Game.game_id == game_id).update(
                {Game.updated_at: Game.updated_at}, synchronize_session=False
            )
            if locked != 1:
                return AttemptReservation(AttemptReservationStatus.FENCED)
        elif self.db.query(Game).filter(Game.game_id == game_id).with_for_update().first() is None:
            return AttemptReservation(AttemptReservationStatus.FENCED)

        projection = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.game_id == game_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > now,
                DailyWorldProjection.source_hash == source_hash,
            )
            .one_or_none()
        )
        if projection is None:
            return AttemptReservation(AttemptReservationStatus.FENCED)

        count = int(
            self.db.query(DailyWorldProjectionAttempt)
            .filter(
                DailyWorldProjectionAttempt.game_id == game_id,
                DailyWorldProjectionAttempt.started_at >= day_start,
                DailyWorldProjectionAttempt.started_at < day_end,
            )
            .count()
        )
        if count >= max_attempts:
            return AttemptReservation(AttemptReservationStatus.DAILY_CAP)
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.lease_expires_at > now,
                DailyWorldProjection.source_hash == source_hash,
                DailyWorldProjection.attempt_count == projection.attempt_count,
            )
            .update(
                {
                    DailyWorldProjection.attempt_count: (
                        DailyWorldProjection.attempt_count + 1
                    ),
                    DailyWorldProjection.lease_expires_at: lease_until,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            return AttemptReservation(AttemptReservationStatus.FENCED)
        attempt_id = self.start_attempt(projection_id, game_id, now)
        return AttemptReservation(
            AttemptReservationStatus.RESERVED,
            attempt_id=attempt_id,
            attempt_count=int(projection.attempt_count) + 1,
        )

    def release_attempt_reservation(
        self,
        projection_id: int,
        attempt_id: int,
        worker_id: str,
        source_hash: str,
        now: datetime,
    ) -> bool:
        """Atomically undo a cancelled pre-provider reservation and lease."""

        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.projection_id == projection_id,
                DailyWorldProjection.status == "running",
                DailyWorldProjection.lease_owner == worker_id,
                DailyWorldProjection.source_hash == source_hash,
                DailyWorldProjection.attempt_count > 0,
            )
            .update(
                {
                    DailyWorldProjection.attempt_count: (
                        DailyWorldProjection.attempt_count - 1
                    ),
                    DailyWorldProjection.lease_expires_at: now,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        deleted = (
            self.db.query(DailyWorldProjectionAttempt)
            .filter(
                DailyWorldProjectionAttempt.attempt_id == attempt_id,
                DailyWorldProjectionAttempt.projection_id == projection_id,
                DailyWorldProjectionAttempt.outcome == "running",
            )
            .delete(synchronize_session=False)
        )
        self.db.flush()
        # A replacement may already have reset this row to a new source/count.
        # The old no-provider ledger must still be removed so it cannot consume
        # the replacement's game/day budget; only the matching old source decrements.
        return deleted == 1 and updated in (0, 1)

    def finish_attempt(
        self,
        attempt_id: int,
        outcome: str,
        error_code: Optional[str],
        now: datetime,
    ) -> None:
        updated = self._finish_attempt_update(attempt_id, outcome, error_code, now)
        self.db.flush()
        if updated == 0:
            logger.warning(
                "daily_world_projection_fenced_write action=finish_attempt attempt_id=%s",
                attempt_id,
            )

    def _finish_attempt_update(
        self,
        attempt_id: int,
        outcome: str,
        error_code: Optional[str],
        now: datetime,
    ) -> int:
        return int(
            self.db.query(DailyWorldProjectionAttempt)
            .filter(
                DailyWorldProjectionAttempt.attempt_id == attempt_id,
                DailyWorldProjectionAttempt.outcome == "running",
            )
            .update(
                {
                    DailyWorldProjectionAttempt.finished_at: now,
                    DailyWorldProjectionAttempt.outcome: outcome,
                    DailyWorldProjectionAttempt.error_code: error_code,
                },
                synchronize_session=False,
            )
        )

    def count_game_attempts_between(
        self, game_id: int, start: datetime, end: datetime
    ) -> int:
        return int(
            self.db.query(DailyWorldProjectionAttempt)
            .filter(
                DailyWorldProjectionAttempt.game_id == game_id,
                DailyWorldProjectionAttempt.started_at >= start,
                DailyWorldProjectionAttempt.started_at <= end,
            )
            .count()
        )

    def _find_identity(
        self, identity: ProjectionIdentity
    ) -> Optional[DailyWorldProjection]:
        return (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id == identity.game_id,
                DailyWorldProjection.event_id == identity.event_id,
                DailyWorldProjection.revision == identity.revision,
            )
            .one_or_none()
        )

    def _ensure_matching_source(
        self,
        existing: DailyWorldProjection,
        identity: ProjectionIdentity,
        source_hash: str,
    ) -> DailyWorldProjection:
        """Return a matching identity or reject a source without ordering authority."""

        if existing.source_hash != source_hash:
            raise ProjectionSourceHashConflict(
                identity, existing.source_hash, source_hash
            )
        return existing

    def replace_projection_source(
        self,
        identity: ProjectionIdentity,
        *,
        expected_old_hash: str,
        new_hash: str,
    ) -> Optional[DailyWorldProjection]:
        """Atomically reset a caller-authorized, reprocessable source revision."""

        if expected_old_hash == new_hash:
            existing = self._find_identity(identity)
            if existing is not None and existing.source_hash == expected_old_hash:
                return existing
            return None

        now = datetime.utcnow()
        updated = (
            self.db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id == identity.game_id,
                DailyWorldProjection.event_id == identity.event_id,
                DailyWorldProjection.revision == identity.revision,
                DailyWorldProjection.source_hash == expected_old_hash,
                DailyWorldProjection.status.in_(REPROCESSABLE_STATUSES),
            )
            .update(
                {
                    DailyWorldProjection.day_index: identity.day_index,
                    DailyWorldProjection.story_date: identity.story_date,
                    DailyWorldProjection.source_hash: new_hash,
                    DailyWorldProjection.status: "pending",
                    DailyWorldProjection.story_patch_json: None,
                    DailyWorldProjection.option_patches_json: None,
                    DailyWorldProjection.coverage_json: None,
                    DailyWorldProjection.attempt_count: 0,
                    DailyWorldProjection.next_attempt_at: now,
                    DailyWorldProjection.lease_owner: None,
                    DailyWorldProjection.lease_expires_at: None,
                    DailyWorldProjection.error_code: None,
                    DailyWorldProjection.applied_at: None,
                    DailyWorldProjection.repair_audit_id: None,
                    DailyWorldProjection.repair_selected_option_index: None,
                    DailyWorldProjection.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        self.db.flush()
        self.db.expire_all()
        if updated != 1:
            existing = self._find_identity(identity)
            if existing is not None:
                self._log_fenced(
                    "replace_projection_source", int(existing.projection_id)
                )
            return None
        return self._find_identity(identity)

    @staticmethod
    def _payload_data(payload: "WorldProjectionPayload") -> dict[str, Any]:
        if hasattr(payload, "model_dump"):
            return payload.model_dump(mode="json")
        if isinstance(payload, dict):
            return dict(payload)
        raise TypeError("world_projection_payload_must_be_serializable")

    @staticmethod
    def _coverage_data(coverage: Optional[CoverageInput]) -> Optional[dict[str, Any]]:
        if coverage is None:
            return None
        if isinstance(coverage, Mapping):
            return dict(coverage)
        data = coverage.model_dump(mode="json")
        if isinstance(data, Mapping):
            return dict(data)
        raise TypeError("world_projection_coverage_must_be_a_mapping")

    def _finish_fenced_update(
        self, action: str, projection_id: int, updated: int
    ) -> bool:
        self.db.flush()
        self.db.expire_all()
        if updated != 1:
            self._log_fenced(action, projection_id)
            return False
        return True

    @staticmethod
    def _log_fenced(action: str, projection_id: int) -> None:
        logger.warning(
            "daily_world_projection_fenced_write action=%s projection_id=%s",
            action,
            projection_id,
        )
