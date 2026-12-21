"""What the agent cost and what it did (docs/AGENT.md#costs-and-traces). Reads only, so both work while it is off.

GET /v1/agent/costs                       this tenant's Claude and video provider money for a month
GET /v1/agent/conversations/{id}/trace    every model call and tool call of each run, with results and cost
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from video_studio.agent import budget, costs
from video_studio.agent_api import RunOut, _owned, _run_out
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import AgentAction, AgentLedgerEntry, AgentMessage, AgentRun, Job, utcnow

router = APIRouter()

_RESULT_CHARS = 2000


class ClaudeCosts(BaseModel):
    reconciled_usd: float
    estimated_usd: float
    charged_usd: float
    reserved_for_reconciled_usd: float
    model_calls: int
    reconciled_calls: int
    estimated_calls: int
    uncertain_calls: int
    refused_calls: int
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int


class ProviderCosts(BaseModel):
    recorded_usd: float
    jobs: int
    jobs_with_a_record: int
    agent_recorded_usd: float
    agent_jobs: int
    not_recorded: list[str]


class CostsOut(BaseModel):
    month: str
    model: str
    price_version: str
    tenant_cap_usd: float | None
    claude: ClaudeCosts
    provider: ProviderCosts


class TraceEvent(BaseModel):
    kind: Literal["model_call", "tool_call"]
    at: datetime
    finished_at: datetime | None = None
    # model_call
    state: str | None = None
    model: str | None = None
    price_version: str | None = None
    provider_message_id: str | None = None
    reserved_usd: float | None = None
    charged_usd: float | None = None
    estimated: bool | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_read_tokens: int | None = None
    note: str | None = None
    # tool_call
    tool: str | None = None
    outcome: str | None = None
    status_code: int | None = None
    arguments: dict | None = None
    result: str | None = None
    job_id: uuid.UUID | None = None
    batch_id: uuid.UUID | None = None
    job_status: str | None = None
    provider_usd: float | None = None


class RunTrace(BaseModel):
    run: RunOut
    events: list[TraceEvent]


@router.get("/v1/agent/costs", response_model=CostsOut)
def agent_costs(
    tenant_id: TenantId,
    db: DbSession,
    month: Annotated[str | None, Query(description="YYYY-MM, UTC; default this month")] = None,
) -> CostsOut:
    """A tenant sees its own money. The deployment's cap and total are the operator's: `video-studio agent-costs`."""
    settings = get_settings()
    try:
        summary = costs.tenant_month(db, tenant_id, month, utcnow())
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "month must look like 2026-10") from exc
    return CostsOut(
        model=settings.agent_model_id,
        price_version=settings.agent_rate_card,
        tenant_cap_usd=settings.agent_tenant_monthly_budget_usd,
        **summary,
    )


def _model_event(entry: AgentLedgerEntry) -> TraceEvent:
    known = entry.state in ("settled", "released")
    charged = (entry.actual_micros or 0) if known else entry.reserved_micros
    return TraceEvent(
        kind="model_call",
        at=entry.created_at,
        finished_at=entry.settled_at,
        state=entry.state,
        model=entry.model,
        price_version=entry.price_version,
        provider_message_id=entry.provider_message_id,
        reserved_usd=entry.reserved_micros / budget.MICROS,
        charged_usd=charged / budget.MICROS,
        estimated=not known,
        input_tokens=entry.input_tokens,
        output_tokens=entry.output_tokens,
        cache_write_tokens=entry.cache_write_tokens,
        cache_read_tokens=entry.cache_read_tokens,
        note=entry.note,
    )


def _tool_results(db: DbSession, conversation_id: uuid.UUID) -> dict[str, str]:
    contents = db.scalars(select(AgentMessage.content).where(AgentMessage.conversation_id == conversation_id))
    return {
        block["tool_use_id"]: block["content"][:_RESULT_CHARS]
        for content in contents
        for block in content
        if block.get("type") == "tool_result"
    }


@router.get("/v1/agent/conversations/{conversation_id}/trace", response_model=list[RunTrace])
def conversation_trace(
    conversation_id: uuid.UUID, tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=50)] = 20
) -> list[RunTrace]:
    """Newest run first; inside a run, in the order things happened. Results are stored tool text: untrusted data."""
    conversation = _owned(db, tenant_id, conversation_id)
    runs = db.scalars(
        select(AgentRun)
        .where(AgentRun.conversation_id == conversation.id)
        .order_by(AgentRun.started_at.desc())
        .limit(limit)
    ).all()
    run_ids = [r.id for r in runs]
    entries = db.scalars(select(AgentLedgerEntry).where(AgentLedgerEntry.run_id.in_(run_ids))).all()
    actions = db.scalars(select(AgentAction).where(AgentAction.run_id.in_(run_ids))).all()
    jobs = {
        row.id: row
        for row in db.execute(
            select(Job.id, Job.status, Job.result).where(
                Job.tenant_id == tenant_id, Job.id.in_([a.job_id for a in actions if a.job_id])
            )
        )
    }
    results = _tool_results(db, conversation.id)
    events: dict[uuid.UUID, list[TraceEvent]] = {run_id: [] for run_id in run_ids}
    for entry in entries:
        events[entry.run_id].append(_model_event(entry))
    for action in actions:
        job = jobs.get(action.job_id)
        events[action.run_id].append(
            TraceEvent(
                kind="tool_call",
                at=action.created_at,
                finished_at=action.finished_at,
                tool=action.tool,
                outcome=action.outcome,
                status_code=action.status_code,
                arguments=action.arguments,
                result=results.get(action.tool_use_id),
                job_id=action.job_id,
                batch_id=action.batch_id,
                job_status=job.status.value if job else None,
                provider_usd=costs.job_provider_usd(job.result) if job else None,
            )
        )
    return [RunTrace(run=_run_out(db, r), events=sorted(events[r.id], key=lambda e: e.at)) for r in runs]
