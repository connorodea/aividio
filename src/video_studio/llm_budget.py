"""Per-plan monthly budget for paid LLM calls made by POST /v1/scripts and POST /v1/research (UPS-694).

The budget is counted from the llm_calls table, one row per attempted call, so there is no counter to drift. The
call is recorded and committed before the provider is called, under the tenant's row lock: concurrent requests from
one tenant cannot together pass the budget, and a call that fails still counts. Limits come from config
(`VS_LLM_CALLS_<PLAN>_MONTHLY`), and billing periods follow the tenant's creation day, as usage.py does.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.config import Settings, get_settings
from video_studio.db import LlmCall, Tenant, utcnow
from video_studio.observability import audit
from video_studio.quotas import billing_period_start, check_llm_calls
from video_studio.usage import plan_for

LlmKind = Literal["script", "research", "intel"]


def monthly_llm_calls(settings: Settings, plan_name: str) -> int:
    """The plan's monthly call budget from config. Unknown plans get the free budget, as plan_for does."""
    budgets = {
        "free": settings.llm_calls_free_monthly,
        "creator": settings.llm_calls_creator_monthly,
        "pro": settings.llm_calls_pro_monthly,
        "business": settings.llm_calls_business_monthly,
        "self_hosted": settings.llm_calls_business_monthly,
    }
    return budgets.get(plan_name, settings.llm_calls_free_monthly)


def spend_llm_call(
    db: Session,
    tenant_id: uuid.UUID,
    kind: LlmKind,
    now: datetime | None = None,
    *,
    count: int = 1,
    settings: Settings | None = None,
) -> None:
    """Admit paid calls for the tenant, or answer 429 with Retry-After. Nothing is called on refusal.

    The full batch is recorded and committed before the first call, including when the provider fails.
    """
    now = now or utcnow()
    settings = settings or get_settings()
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    anchor = tenant.created_at.day
    start = billing_period_start(now, anchor)
    period_start = datetime.combine(start, datetime.min.time(), tzinfo=now.tzinfo)
    used = db.scalar(
        select(func.count())
        .select_from(LlmCall)
        .where(LlmCall.tenant_id == tenant_id, LlmCall.created_at >= period_start)
    )
    limit = monthly_llm_calls(settings, plan_for(tenant).name)
    decision = check_llm_calls(limit, int(used or 0) + count - 1, start, now, anchor_day=anchor)
    if not decision.allowed:
        db.rollback()  # release the tenant row lock before answering
        audit("llm_budget_exhausted", kind=kind)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s)},
        )
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(
        db,
        settings,
        tenant_id,
        operation=f"llm.{kind}",
        now=now,
        rollback_on_deny=True,
    )
    db.add_all(LlmCall(tenant_id=tenant_id, kind=kind, created_at=now) for _ in range(count))
    db.commit()
