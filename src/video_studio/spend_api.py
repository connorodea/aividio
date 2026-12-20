"""Unified tenant spend summary API (`GET /v1/account/spend`).

Aggregates provider reservations (`entry_kind="provider"`), conversational agent LLM spend
(`entry_kind="agent"`), and Studio usage (`entry_kind="studio"` + `studio_usage`) against
the tenant's configured plan monthly USD cap, alongside synchronous CPU concurrency quota.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from video_studio import spend
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings

router = APIRouter()


class SpendCapOut(BaseModel):
    monthly_usd: float | None
    reason: str | None
    provider_cap_usd: float | None
    agent_cap_usd: float | None


class SpendTotalsOut(BaseModel):
    settled_usd: float
    reserved_usd: float
    uncertain_usd: float
    charged_usd: float
    remaining_usd: float | None
    utilization_pct: float | None
    over_cap: bool
    blocked: bool


class SpendSourceOut(BaseModel):
    settled_usd: float
    reserved_usd: float
    uncertain_usd: float
    charged_usd: float
    entries: int
    unresolved: int


class StudioSpendSourceOut(SpendSourceOut):
    usage: dict[str, dict[str, Any]]
    unpriced_kinds: list[dict[str, Any]]


class SpendSourcesOut(BaseModel):
    provider: SpendSourceOut
    agent: SpendSourceOut
    studio: StudioSpendSourceOut


class ComputeQuotaOut(BaseModel):
    max_concurrent_cpu_ops: int
    active_cpu_ops: int


class AccountSpendOut(BaseModel):
    tenant_id: str
    plan: str
    month: str
    period_start: str
    period_end: str
    enforcement_mode: Literal["warn", "enforce"]
    cap: SpendCapOut
    totals: SpendTotalsOut
    sources: SpendSourcesOut
    compute_quota: ComputeQuotaOut


@router.get("/v1/account/spend", response_model=AccountSpendOut)
def get_account_spend(
    tenant_id: TenantId,
    db: DbSession,
    month: Annotated[str | None, Query(description="YYYY-MM, UTC; default this month")] = None,
) -> AccountSpendOut:
    """Unified tenant monthly spend across provider, agent, and studio usage vs plan cap."""
    settings = get_settings()
    try:
        summary = spend.account_spend_summary(db, settings, tenant_id, month=month)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "month must look like 2026-10") from exc
    return AccountSpendOut(**summary)
