"""Tenant-scoped provider budget reservations, summary, and reconciliation API.

GET  /v1/budget/summary                            aggregate monthly/job spend, caps, and unresolved entries
GET  /v1/budget/reservations                       list this tenant's provider budget reservations
GET  /v1/budget/reservations/{reservation_id}      inspect one reservation owned by this tenant
POST /v1/budget/reservations/{reservation_id}/reconcile  reconcile an uncertain or stale reservation
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.providers import budget as provider_budget

router = APIRouter()


class BudgetReservationOut(BaseModel):
    id: str
    tenant_id: str | None
    job_id: str | None
    entry_kind: str
    state: str
    provider: str | None
    model: str
    operation: str | None
    idempotency_key: str | None
    provider_request_id: str | None
    reserved_usd: float
    actual_usd: float | None
    charged_usd: float
    estimated: bool
    attempts: int
    note: str | None
    created_at: str
    updated_at: str | None
    settled_at: str | None


class BudgetSummaryOut(BaseModel):
    month: str
    job_id: str | None
    tenant_cap_usd: float | None
    settled_usd: float
    reserved_usd: float
    uncertain_usd: float
    charged_usd: float
    remaining_tenant_usd: float | None
    reservations: int
    settled_count: int
    reserved_count: int
    uncertain_count: int
    released_count: int
    unresolved_count: int
    to_reconcile: list[BudgetReservationOut]


class BudgetReconcileIn(BaseModel):
    actual_usd: float | None = Field(default=None, ge=0)
    release: bool = False
    note: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _one_mode(self) -> BudgetReconcileIn:
        if self.release and self.actual_usd is not None:
            raise ValueError("specify either actual_usd or release, not both")
        if not self.release and self.actual_usd is None:
            raise ValueError("actual_usd is required unless release is true")
        return self


@router.get("/v1/budget/summary", response_model=BudgetSummaryOut)
def get_budget_summary(
    tenant_id: TenantId,
    db: DbSession,
    month: Annotated[str | None, Query(description="YYYY-MM, UTC; default this month")] = None,
    job_id: Annotated[uuid.UUID | None, Query(description="Filter summary to one job UUID")] = None,
) -> BudgetSummaryOut:
    settings = get_settings()
    try:
        summary = provider_budget.budget_summary(db, settings, tenant_id, month=month, job_id=job_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "month must look like 2026-10") from exc
    return BudgetSummaryOut(**summary)


@router.get("/v1/budget/reservations", response_model=list[BudgetReservationOut])
def get_budget_reservations(
    tenant_id: TenantId,
    db: DbSession,
    job_id: Annotated[uuid.UUID | None, Query(description="Filter by job UUID")] = None,
    state: Annotated[
        Literal["reserved", "settled", "released", "uncertain"] | None,
        Query(description="Filter by reservation state"),
    ] = None,
    provider: Annotated[str | None, Query(description="Filter by provider name")] = None,
    month: Annotated[str | None, Query(description="YYYY-MM, UTC")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[BudgetReservationOut]:
    try:
        rows = provider_budget.list_reservations(
            db,
            tenant_id,
            job_id=job_id,
            state=state,
            provider=provider,
            month=month,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "month must look like 2026-10") from exc
    return [BudgetReservationOut(**provider_budget.serialize_reservation(row)) for row in rows]


@router.get("/v1/budget/reservations/{reservation_id}", response_model=BudgetReservationOut)
def get_budget_reservation(
    reservation_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> BudgetReservationOut:
    entry = provider_budget.get_reservation(db, tenant_id, reservation_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "budget reservation not found")
    return BudgetReservationOut(**provider_budget.serialize_reservation(entry))


@router.post("/v1/budget/reservations/{reservation_id}/reconcile", response_model=BudgetReservationOut)
def reconcile_budget_reservation(
    reservation_id: uuid.UUID,
    body: BudgetReconcileIn,
    tenant_id: TenantId,
    db: DbSession,
) -> BudgetReservationOut:
    settings = get_settings()
    try:
        entry = provider_budget.reconcile_entry(
            db,
            tenant_id,
            reservation_id,
            actual_usd=body.actual_usd,
            release=body.release,
            note=body.note,
            stale_after_s=settings.provider_reservation_stale_seconds,
        )
    except provider_budget.ReservationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except provider_budget.ReconcileRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return BudgetReservationOut(**provider_budget.serialize_reservation(entry))
