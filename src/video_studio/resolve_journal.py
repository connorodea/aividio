"""Experimental durable ledger for Resolve mutation attempts.

This module does not install its table or authorize tenants. A migration and
integration with FilmFusion's existing job service are required before use.
"""

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from video_studio.db import Base, Job, JobStatus
from video_studio.resolve_timeline_plan import CreateTimelinePlan


class ResolveAttempt(Base):
    __tablename__ = "resolve_mutation_attempts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "operation_id", name="uq_resolve_attempt_tenant_operation"),
        CheckConstraint("status IN ('dispatched', 'applied', 'unknown')", name="status"),
        CheckConstraint(
            "(status = 'applied' AND timeline_id IS NOT NULL) OR "
            "(status IN ('dispatched', 'unknown') AND timeline_id IS NULL)",
            name="timeline_status",
        ),
        CheckConstraint("length(fingerprint) = 64", name="fingerprint_length"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    timeline_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recovery_intent: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)


class ResolveJournalError(RuntimeError):
    """The attempt could not be updated safely."""


@dataclass(frozen=True)
class ResolveAttemptSnapshot:
    operation_id: str
    fingerprint: str
    status: str
    timeline_id: str | None
    recovery_intent: dict | None = None
    job_id: uuid.UUID | None = None

    def validated_recovery_plan(self) -> CreateTimelinePlan | None:
        """Check stored intent against the attempt; never authorize or execute it."""
        if self.recovery_intent is None:
            return None
        try:
            plan = CreateTimelinePlan.from_recovery_record(self.recovery_intent)
        except (TypeError, ValueError) as exc:
            raise ResolveJournalError("invalid stored recovery intent") from exc
        if plan.fingerprint() != self.fingerprint:
            raise ResolveJournalError("stored recovery intent does not match attempt")
        return plan


@dataclass(frozen=True)
class ResolveUnresolvedAttempt:
    cursor: int
    attempt: ResolveAttemptSnapshot


def _validate_id(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("tenant and operation identifiers are required")


def _tenant_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("tenant identifier must be a UUID") from exc


class ResolveJournal:
    """Atomic attempt records backed by the supplied application database.

    Every duplicate dispatch fails closed, including same-key retries. An
    interrupted dispatched attempt requires reconciliation, not re-execution.
    The caller supplies tenant identity from its existing authorization layer.
    """

    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    async def list_unresolved(
        self, tenant_id: str, *, after: int = 0, limit: int = 100
    ) -> tuple[ResolveUnresolvedAttempt, ...]:
        """List a tenant's uncertain attempts, including possibly active work.

        A cursor is only a paging aid. It is not evidence that a worker has
        stopped, and this method never changes an attempt or authorizes a retry.
        """
        tenant = _tenant_id(tenant_id)
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid unresolved attempt page")
        return await asyncio.to_thread(self._list_unresolved, tenant, after, limit)

    def _list_unresolved(self, tenant_id: uuid.UUID, after: int, limit: int) -> tuple[ResolveUnresolvedAttempt, ...]:
        with self._session_factory() as db:
            rows = db.scalars(
                select(ResolveAttempt)
                .where(
                    ResolveAttempt.tenant_id == tenant_id,
                    ResolveAttempt.status.in_(("dispatched", "unknown")),
                    ResolveAttempt.id > after,
                )
                .order_by(ResolveAttempt.id)
                .limit(limit)
            )
            return tuple(
                ResolveUnresolvedAttempt(
                    cursor=row.id,
                    attempt=ResolveAttemptSnapshot(
                        operation_id=row.operation_id,
                        fingerprint=row.fingerprint,
                        status=row.status,
                        timeline_id=row.timeline_id,
                    ),
                )
                for row in rows
            )

    async def get(self, tenant_id: str, operation_id: str) -> ResolveAttemptSnapshot | None:
        """Read one tenant-scoped attempt for reconciliation; never dispatch it."""
        tenant = _tenant_id(tenant_id)
        _validate_id(operation_id)
        return await asyncio.to_thread(self._get, tenant, operation_id)

    def _get(self, tenant_id: uuid.UUID, operation_id: str) -> ResolveAttemptSnapshot | None:
        with self._session_factory() as db:
            row = db.scalar(
                select(ResolveAttempt).where(
                    ResolveAttempt.tenant_id == tenant_id, ResolveAttempt.operation_id == operation_id
                )
            )
            if row is None:
                return None
            if (
                row.job_id is not None
                and db.scalar(select(Job.id).where(Job.id == row.job_id, Job.tenant_id == tenant_id)) is None
            ):
                raise ResolveJournalError("stored job does not belong to attempt tenant")
            return ResolveAttemptSnapshot(
                operation_id=row.operation_id,
                fingerprint=row.fingerprint,
                status=row.status,
                timeline_id=row.timeline_id,
                recovery_intent=row.recovery_intent,
                job_id=row.job_id,
            )

    async def dispatch_for_job(self, tenant_id: str, job_id: str, operation_id: str, plan: CreateTimelinePlan) -> bool:
        """Reserve a plan for a running tenant-owned job in one transaction.

        This checks job ownership, not project or asset authorization. A stale
        job can still be requeued while its old Resolve call is in flight.
        """
        tenant = _tenant_id(tenant_id)
        try:
            job = uuid.UUID(job_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("job identifier must be a UUID") from exc
        _validate_id(operation_id)
        if not isinstance(plan, CreateTimelinePlan):
            raise TypeError("a validated timeline plan is required")
        return await asyncio.to_thread(self._dispatch_for_job, tenant, job, operation_id, plan)

    def _dispatch_for_job(
        self, tenant_id: uuid.UUID, job_id: uuid.UUID, operation_id: str, plan: CreateTimelinePlan
    ) -> bool:
        with self._session_factory() as db:
            job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).with_for_update())
            if job is None or job.status != JobStatus.RUNNING or job.cancel_requested or job.purged_at is not None:
                raise ResolveJournalError("job is unavailable for Resolve dispatch")
            db.add(
                ResolveAttempt(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    operation_id=operation_id,
                    fingerprint=plan.fingerprint(),
                    recovery_intent=plan.recovery_record(),
                    status="dispatched",
                )
            )
            try:
                db.commit()
                return True
            except IntegrityError:
                db.rollback()
                existing = db.scalar(
                    select(ResolveAttempt.id).where(
                        ResolveAttempt.tenant_id == tenant_id, ResolveAttempt.operation_id == operation_id
                    )
                )
                if existing is None:
                    raise
                return False

    async def dispatch(
        self, tenant_id: str, operation_id: str, fingerprint: str, *, recovery_intent: dict | None = None
    ) -> bool:
        tenant = _tenant_id(tenant_id)
        _validate_id(operation_id)
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("fingerprint must be a lowercase SHA-256 digest")
        if recovery_intent is not None:
            plan = CreateTimelinePlan.from_recovery_record(recovery_intent)
            if plan.fingerprint() != fingerprint:
                raise ValueError("intent does not match fingerprint")
            recovery_intent = plan.recovery_record()
        return await asyncio.to_thread(self._dispatch, tenant, operation_id, fingerprint, recovery_intent)

    def _dispatch(
        self, tenant_id: uuid.UUID, operation_id: str, fingerprint: str, recovery_intent: dict | None
    ) -> bool:
        with self._session_factory() as db:
            db.add(
                ResolveAttempt(
                    tenant_id=tenant_id,
                    operation_id=operation_id,
                    fingerprint=fingerprint,
                    status="dispatched",
                    recovery_intent=recovery_intent,
                )
            )
            try:
                db.commit()
                return True
            except IntegrityError:
                db.rollback()
                existing = db.scalar(
                    select(ResolveAttempt.id).where(
                        ResolveAttempt.tenant_id == tenant_id, ResolveAttempt.operation_id == operation_id
                    )
                )
                if existing is None:
                    raise
                return False

    async def applied(self, tenant_id: str, operation_id: str, timeline_id: str) -> None:
        _validate_id(timeline_id)
        await self._finish(tenant_id, operation_id, "applied", timeline_id)

    async def unknown(self, tenant_id: str, operation_id: str) -> None:
        await self._finish(tenant_id, operation_id, "unknown", None)

    async def _finish(
        self,
        tenant_id: str,
        operation_id: str,
        status: str,
        timeline_id: str | None,
        *,
        expected_job_id: uuid.UUID | None = None,
    ) -> None:
        tenant = _tenant_id(tenant_id)
        _validate_id(operation_id)
        await asyncio.to_thread(self._finish_sync, tenant, operation_id, status, timeline_id, expected_job_id)

    def _finish_sync(
        self,
        tenant_id: uuid.UUID,
        operation_id: str,
        status: str,
        timeline_id: str | None,
        expected_job_id: uuid.UUID | None,
    ) -> None:
        with self._session_factory() as db:
            statement = update(ResolveAttempt).where(
                ResolveAttempt.tenant_id == tenant_id,
                ResolveAttempt.operation_id == operation_id,
                ResolveAttempt.status == "dispatched",
            )
            if expected_job_id is not None:
                statement = statement.where(
                    ResolveAttempt.job_id == expected_job_id,
                    select(Job.id).where(Job.id == expected_job_id, Job.tenant_id == tenant_id).exists(),
                )
            else:
                # This prevents bypassing an existing binding. An orphan whose
                # job was deleted is still indistinguishable from unbound work.
                statement = statement.where(ResolveAttempt.job_id.is_(None))
            result = db.execute(statement.values(status=status, timeline_id=timeline_id))
            if result.rowcount != 1:
                db.rollback()
                raise ResolveJournalError("attempt is missing or not in dispatched state")
            db.commit()


class ResolveJobTimelineJournal:
    """Bind the experimental timeline journal interface to one tenant and job.

    This is not an authorizer or worker fence. Callers must obtain the tenant
    and job from trusted application context and separately authorize resources.
    """

    def __init__(self, journal: ResolveJournal, tenant_id: str, job_id: str):
        self._journal = journal
        self._tenant = _tenant_id(tenant_id)
        try:
            self._job = uuid.UUID(job_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("job identifier must be a UUID") from exc

    def _check_tenant(self, tenant_id: str) -> None:
        if _tenant_id(tenant_id) != self._tenant:
            raise ResolveJournalError("journal tenant does not match")

    async def dispatch(
        self, tenant_id: str, operation_id: str, fingerprint: str, *, recovery_intent: dict | None = None
    ) -> bool:
        self._check_tenant(tenant_id)
        plan = CreateTimelinePlan.from_recovery_record(recovery_intent)
        if plan.fingerprint() != fingerprint:
            raise ResolveJournalError("intent does not match fingerprint")
        return await self._journal.dispatch_for_job(str(self._tenant), str(self._job), operation_id, plan)

    async def applied(self, tenant_id: str, operation_id: str, timeline_id: str) -> None:
        self._check_tenant(tenant_id)
        _validate_id(timeline_id)
        await self._journal._finish(str(self._tenant), operation_id, "applied", timeline_id, expected_job_id=self._job)

    async def unknown(self, tenant_id: str, operation_id: str) -> None:
        self._check_tenant(tenant_id)
        await self._journal._finish(str(self._tenant), operation_id, "unknown", None, expected_job_id=self._job)
