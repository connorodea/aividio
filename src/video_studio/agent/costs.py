"""What the agent and the videos cost: Claude from the ledger, video providers from what each job recorded.

Claude is split into reconciled money (the provider's usage, or an operator's correction) and estimates (reservations
whose charge is not known). Provider figures are only what a job wrote down; NOT_RECORDED names what no job records, so
a total is never read as complete.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from video_studio.agent import budget
from video_studio.db import AgentAction, AgentLedgerEntry, Job

NOT_RECORDED = (
    "the script-writing model call on jobs without medical research",
    "research and paid media on a job or attempt that failed",
    "a video provider's invoice: media figures use the configured price per item",
)


def month_range(month: str | None, now: datetime) -> tuple[datetime, datetime]:
    """The UTC start of a "YYYY-MM" month (default: this one) and of the next. Raises ValueError for anything else."""
    start = budget.month_start(now)
    if month is not None:
        if len(month) != 7:
            raise ValueError("month must look like 2026-10")
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC)
    return start, start.replace(year=start.year + start.month // 12, month=start.month % 12 + 1)


def job_provider_usd(result: Any) -> float | None:
    """The video provider money a job's stored result records, or None if it records none."""
    if not isinstance(result, dict):
        return None

    def recorded(section: Any) -> float | None:
        value = section.get("cost_usd") if isinstance(section, dict) else None
        return float(value) if isinstance(value, int | float) else None

    # The director's total already includes its research.
    pipeline = recorded(result.get("director"))
    if pipeline is None:
        pipeline = recorded(result.get("research"))
    media = result.get("media_cost_usd")
    media = float(media) if isinstance(media, int | float) else None
    parts = [v for v in (pipeline, media, recorded(result.get("metadata"))) if v is not None]
    return round(sum(parts), 6) if parts else None


def claude_summary(db: Session, start: datetime, end: datetime, tenant_id: uuid.UUID | None = None) -> dict:
    query = select(AgentLedgerEntry).where(
        AgentLedgerEntry.entry_kind == "agent",
        AgentLedgerEntry.created_at >= start,
        AgentLedgerEntry.created_at < end,
    )
    if tenant_id is not None:
        query = query.where(AgentLedgerEntry.tenant_id == tenant_id)
    entries = db.execute(query).scalars().all()
    settled = [e for e in entries if e.state == "settled"]
    unknown = [e for e in entries if e.state in ("reserved", "uncertain")]
    reconciled, estimated = sum(e.actual_micros or 0 for e in settled), sum(e.reserved_micros for e in unknown)
    return {
        "reconciled_usd": reconciled / budget.MICROS,
        "estimated_usd": estimated / budget.MICROS,
        "charged_usd": (reconciled + estimated) / budget.MICROS,
        # What settled calls had reserved: the largest they could have cost, next to what they did cost.
        "reserved_for_reconciled_usd": sum(e.reserved_micros for e in settled) / budget.MICROS,
        "model_calls": len(entries),
        "reconciled_calls": len(settled),
        "estimated_calls": len(unknown),
        "uncertain_calls": sum(e.state == "uncertain" for e in entries),
        "refused_calls": sum(e.state == "released" for e in entries),
        "input_tokens": sum(e.input_tokens or 0 for e in settled),
        "output_tokens": sum(e.output_tokens or 0 for e in settled),
        "cache_write_tokens": sum(e.cache_write_tokens or 0 for e in settled),
        "cache_read_tokens": sum(e.cache_read_tokens or 0 for e in settled),
    }


def provider_summary(db: Session, tenant_id: uuid.UUID, start: datetime, end: datetime) -> dict:
    rows = db.execute(
        select(Job.id, Job.result).where(Job.tenant_id == tenant_id, Job.created_at >= start, Job.created_at < end)
    ).all()
    actions = [AgentAction.tenant_id == tenant_id]
    single_jobs = select(AgentAction.job_id).where(*actions, AgentAction.job_id.is_not(None))
    batches = select(AgentAction.batch_id).where(*actions, AgentAction.batch_id.is_not(None))
    by_agent = set(
        db.scalars(
            select(Job.id).where(
                Job.tenant_id == tenant_id,
                Job.created_at >= start,
                Job.created_at < end,
                or_(Job.id.in_(single_jobs), Job.batch_id.in_(batches)),
            )
        )
    )
    costs = {job_id: job_provider_usd(result) for job_id, result in rows}
    recorded = {job_id: usd for job_id, usd in costs.items() if usd is not None}
    return {
        "recorded_usd": round(sum(recorded.values()), 6),
        "jobs": len(rows),
        "jobs_with_a_record": len(recorded),
        "agent_recorded_usd": round(sum(usd for job_id, usd in recorded.items() if job_id in by_agent), 6),
        "agent_jobs": sum(job_id in by_agent for job_id in costs),
        "not_recorded": list(NOT_RECORDED),
    }


def tenant_month(db: Session, tenant_id: uuid.UUID, month: str | None, now: datetime) -> dict:
    start, end = month_range(month, now)
    return {
        "month": start.strftime("%Y-%m"),
        "claude": claude_summary(db, start, end, tenant_id),
        "provider": provider_summary(db, tenant_id, start, end),
    }
