"""Internal timeline-create coordinator; not exposed to the product API."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from video_studio.resolve_fence import ResolveOutcomeUnknown, settle_before_cancellation
from video_studio.resolve_mcp_adapter import ResolveMCPAdapter, ResolveMCPError
from video_studio.resolve_timeline_plan import CreateTimelinePlan
from video_studio.resolve_worker_lock import resolve_worker_lock


class TimelineAuthorizer(Protocol):
    async def authorize(self, tenant_id: str, plan: CreateTimelinePlan) -> bool:
        """Verify tenant ownership of project and every referenced clip."""
        ...


class TimelineJournal(Protocol):
    async def dispatch(
        self, tenant_id: str, operation_id: str, fingerprint: str, *, recovery_intent: dict | None = None
    ) -> bool:
        """Atomically persist a new dispatched attempt; reject every duplicate."""
        ...

    async def applied(self, tenant_id: str, operation_id: str, timeline_id: str) -> None:
        """Persist the successful returned ID before another request may proceed."""
        ...

    async def unknown(self, tenant_id: str, operation_id: str) -> None:
        """Persist an unresolved outcome; retries require separate reconciliation."""
        ...


@dataclass(frozen=True)
class TimelineCreated:
    id: str
    name: str
    cancellation_requested: bool


class TimelineExecutor:
    """Coordinate a create request using trusted application-provided controls.

    This is not wired into FilmFusion's API. Callers must supply a real
    tenant-aware authorizer and durable atomic journal. The cooperative lock
    cannot stop non-cooperating clients from changing Resolve's current project.
    """

    def __init__(
        self,
        adapter: ResolveMCPAdapter,
        authorizer: TimelineAuthorizer,
        journal: TimelineJournal,
        lock_path: Path,
        *,
        allow_experimental_mutation: bool = False,
    ):
        self._adapter = adapter
        self._authorizer = authorizer
        self._journal = journal
        self._lock_path = lock_path
        self._allow_experimental_mutation = allow_experimental_mutation is True

    async def create(self, tenant_id: str, operation_id: str, plan: CreateTimelinePlan) -> TimelineCreated:
        if not self._allow_experimental_mutation:
            raise ResolveMCPError("experimental Resolve mutations are disabled")
        if not isinstance(plan, CreateTimelinePlan):
            raise TypeError("a validated timeline plan is required")
        if not all(
            isinstance(value, str) and value.strip() and len(value) <= 128 for value in (tenant_id, operation_id)
        ):
            raise ValueError("tenant and operation identifiers are required")
        with resolve_worker_lock(self._lock_path, timeout=0):
            if await self._authorizer.authorize(tenant_id, plan) is not True:
                raise PermissionError("timeline operation is not authorized")
            project = await self._adapter.get_current_project()
            if project["id"] != plan.project_id:
                raise ResolveMCPError("Resolve current project does not match the expected project")
            dispatch = await settle_before_cancellation(
                self._journal.dispatch(
                    tenant_id, operation_id, plan.fingerprint(), recovery_intent=plan.recovery_record()
                )
            )
            if dispatch.cancellation_requested:
                if dispatch.value is True:
                    try:
                        await settle_before_cancellation(self._journal.unknown(tenant_id, operation_id))
                    except ResolveOutcomeUnknown as exc:
                        exc.cancellation_requested = True
                        raise
                raise asyncio.CancelledError
            if dispatch.value is not True:
                raise ResolveMCPError("timeline operation was already dispatched or rejected")
            try:
                result = await settle_before_cancellation(self._adapter._create_timeline(plan))
            except ResolveOutcomeUnknown as exc:
                try:
                    recorded = await settle_before_cancellation(self._journal.unknown(tenant_id, operation_id))
                except ResolveOutcomeUnknown as journal_exc:
                    journal_exc.cancellation_requested |= exc.cancellation_requested
                    raise
                exc.cancellation_requested = exc.cancellation_requested or recorded.cancellation_requested
                raise
            try:
                recorded = await settle_before_cancellation(
                    self._journal.applied(tenant_id, operation_id, result.value["id"])
                )
            except ResolveOutcomeUnknown as exc:
                exc.cancellation_requested |= result.cancellation_requested
                raise
            return TimelineCreated(
                id=result.value["id"],
                name=result.value["name"],
                cancellation_requested=result.cancellation_requested or recorded.cancellation_requested,
            )
