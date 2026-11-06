"""Run the agent at set times (docs/AGENT.md#schedules).

POST /v1/agent/schedules                  make a schedule
GET  /v1/agent/schedules                  this tenant's schedules
GET  /v1/agent/schedules/{id}             one
POST /v1/agent/schedules/{id}/pause       stop dispatching; works while the agent is off
POST /v1/agent/schedules/{id}/resume      dispatch again, from the next time after now
POST /v1/agent/schedules/{id}/cancel      stop for good; works while the agent is off
GET  /v1/agent/schedules/{id}/occurrences each due time and what became of it
GET  /v1/agent/alerts                     schedules the server stopped; works while the agent is off
POST /v1/agent/alerts/{id}/read           mark one read; works while the agent is off
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.agent import runner, schedules
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import AgentAlert, AgentOccurrence, AgentSchedule, Tenant, utcnow
from video_studio.observability import audit

router = APIRouter()

# A schedule that may make or restart schedules could multiply its own spending, so none of these can be granted to one.
SCHEDULE_TOOLS = frozenset({"create_schedule", "resume_schedule", "cancel_schedule", "forget_note"})


class ScheduleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=8000)
    mode: Literal["cron", "continuous"] = "cron"
    cron: str | None = Field(
        default=None, max_length=100, description="mode cron: minute hour day-of-month month day-of-week; 0 is Sunday"
    )
    time_zone: str | None = Field(
        default=None, max_length=64, description="mode cron: IANA name, such as America/Denver"
    )
    missed_policy: Literal["skip", "run_once"] = "skip"
    delay_seconds: int | None = Field(default=None, gt=0, description="mode continuous: wait after each run ends")
    max_runs: int | None = Field(default=None, gt=0, description="mode continuous: stop after this many runs")
    granted_tools: list[str] = Field(default_factory=list, max_length=50)
    max_usd_per_run: float | None = Field(default=None, gt=0)
    max_paid_actions: int | None = Field(default=None, ge=0)


class ScheduleOut(BaseModel):
    id: uuid.UUID
    name: str
    prompt: str
    cron: str
    time_zone: str
    missed_policy: str
    mode: str
    delay_seconds: int | None
    max_runs: int | None
    runs_done: int
    status: str
    pause_reason: str | None
    granted_tools: list[str]
    max_usd_per_run: float | None
    max_paid_actions: int | None
    next_run_at: datetime | None
    consecutive_failures: int
    created_at: datetime
    updated_at: datetime


class OccurrenceOut(BaseModel):
    id: uuid.UUID
    scheduled_for: datetime
    status: str
    detail: str | None
    conversation_id: uuid.UUID | None
    run_id: uuid.UUID | None
    started_at: datetime | None
    finished_at: datetime | None


class AlertOut(BaseModel):
    id: uuid.UUID
    schedule_id: uuid.UUID
    schedule_name: str
    reason: str
    created_at: datetime
    read_at: datetime | None


def _check_mode(body: ScheduleCreate) -> None:
    """Raises BadSchedule if the fields do not fit the mode. The limits are the server's; a request cannot lift them."""
    settings = get_settings()
    if body.mode == "cron":
        if body.cron is None or body.time_zone is None:
            raise schedules.BadSchedule("a cron schedule needs cron and time_zone")
        if body.delay_seconds is not None or body.max_runs is not None:
            raise schedules.BadSchedule("delay_seconds and max_runs are only for mode continuous")
        return
    if body.cron is not None or body.time_zone is not None:
        raise schedules.BadSchedule("cron and time_zone are only for mode cron")
    if body.delay_seconds is None or body.max_runs is None:
        raise schedules.BadSchedule("a continuous schedule needs delay_seconds and max_runs")
    if body.delay_seconds < settings.agent_continuous_min_delay_seconds:
        raise schedules.BadSchedule(f"delay_seconds must be at least {settings.agent_continuous_min_delay_seconds}")
    if body.max_runs > settings.agent_continuous_max_runs:
        raise schedules.BadSchedule(f"max_runs must be at most {settings.agent_continuous_max_runs}")


def _require_available() -> None:
    reason = runner.unavailable_reason(get_settings())
    if reason:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _owned(db: Session, tenant_id: uuid.UUID, schedule_id: uuid.UUID, *, lock: bool = False) -> AgentSchedule:
    query = select(AgentSchedule).where(AgentSchedule.id == schedule_id, AgentSchedule.tenant_id == tenant_id)
    row = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")
    return row


def _out(row: AgentSchedule) -> ScheduleOut:
    return ScheduleOut.model_validate(row, from_attributes=True)


@router.post("/v1/agent/schedules", status_code=status.HTTP_201_CREATED, response_model=ScheduleOut)
def create_schedule(body: ScheduleCreate, tenant_id: TenantId, db: DbSession) -> ScheduleOut:
    from video_studio.agent import tools

    _require_available()
    settings = get_settings()
    allowed = sorted(set(tools.grantable()) - SCHEDULE_TOOLS)
    unknown = set(body.granted_tools) - set(allowed)
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"not a tool a schedule can be given; choose from {', '.join(allowed)}",
        )
    try:
        _check_mode(body)
        # A continuous schedule starts on the next dispatch pass.
        first = (
            utcnow()
            if body.mode == "continuous"
            else schedules.first_run(settings, body.cron, body.time_zone, utcnow())
        )
    except schedules.BadSchedule as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    # The tenant's row lock makes the count below exact under concurrent requests.
    db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
    kept = db.scalar(
        select(func.count())
        .select_from(AgentSchedule)
        .where(AgentSchedule.tenant_id == tenant_id, AgentSchedule.status.not_in(("cancelled", "finished")))
    )
    if kept >= settings.agent_schedule_max_per_tenant:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"this account already has {kept} schedules, the most allowed; cancel one first",
        )
    row = AgentSchedule(
        tenant_id=tenant_id,
        name=body.name,
        prompt=body.prompt,
        mode=body.mode,
        cron=" ".join((body.cron or "").split()),
        time_zone=body.time_zone or "UTC",
        missed_policy=body.missed_policy,
        delay_seconds=body.delay_seconds,
        max_runs=body.max_runs,
        granted_tools=sorted(set(body.granted_tools)),
        max_usd_per_run=body.max_usd_per_run,
        max_paid_actions=body.max_paid_actions,
        next_run_at=first,
    )
    db.add(row)
    db.commit()
    audit("agent.schedule_created", schedule_id=str(row.id), tools=row.granted_tools)
    return _out(row)


@router.get("/v1/agent/schedules", response_model=list[ScheduleOut])
def list_schedules(
    tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[ScheduleOut]:
    query = (
        select(AgentSchedule)
        .where(AgentSchedule.tenant_id == tenant_id)
        .order_by(AgentSchedule.created_at.desc())
        .limit(limit)
    )
    return [_out(r) for r in db.execute(query).scalars()]


@router.get("/v1/agent/schedules/{schedule_id}", response_model=ScheduleOut)
def get_schedule(schedule_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ScheduleOut:
    return _out(_owned(db, tenant_id, schedule_id))


@router.post("/v1/agent/schedules/{schedule_id}/pause", response_model=ScheduleOut)
def pause_schedule(schedule_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ScheduleOut:
    """Already paused stays as it is, so the reason the server paused it is not lost."""
    row = _owned(db, tenant_id, schedule_id, lock=True)
    if row.status in ("cancelled", "finished"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"this schedule is {row.status}")
    if row.status == "paused":
        return _out(row)
    row.status, row.updated_at = "paused", utcnow()
    db.commit()
    audit("agent.schedule_paused", schedule_id=str(row.id))
    return _out(row)


@router.post("/v1/agent/schedules/{schedule_id}/resume", response_model=ScheduleOut)
def resume_schedule(schedule_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ScheduleOut:
    """Times passed while paused are not made up: this is the user's choice to start again from now."""
    _require_available()
    row = _owned(db, tenant_id, schedule_id, lock=True)
    if row.status in ("cancelled", "finished"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"this schedule is {row.status}")
    now = utcnow()
    row.consecutive_failures, row.updated_at = 0, now
    if row.mode == "continuous":
        upcoming = now + schedules.retry_delay(get_settings(), row)
    else:
        upcoming = schedules.next_after(schedules.parse_cron(row.cron), schedules.parse_zone(row.time_zone), now)
    if upcoming is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this cron has no more times to run")
    row.status, row.pause_reason, row.next_run_at = "active", None, upcoming
    db.commit()
    audit("agent.schedule_resumed", schedule_id=str(row.id))
    return _out(row)


@router.post("/v1/agent/schedules/{schedule_id}/cancel", response_model=ScheduleOut)
def cancel_schedule(schedule_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ScheduleOut:
    """Final. An occurrence that already started finishes; a queued one does not start. History stays."""
    row = _owned(db, tenant_id, schedule_id, lock=True)
    row.status, row.pause_reason, row.next_run_at, row.updated_at = "cancelled", None, None, utcnow()
    db.commit()
    audit("agent.schedule_cancelled", schedule_id=str(row.id))
    return _out(row)


@router.get("/v1/agent/schedules/{schedule_id}/occurrences", response_model=list[OccurrenceOut])
def list_occurrences(
    schedule_id: uuid.UUID, tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> list[OccurrenceOut]:
    row = _owned(db, tenant_id, schedule_id)
    query = (
        select(AgentOccurrence)
        .where(AgentOccurrence.schedule_id == row.id)
        .order_by(AgentOccurrence.scheduled_for.desc())
        .limit(limit)
    )
    return [OccurrenceOut.model_validate(o, from_attributes=True) for o in db.execute(query).scalars()]


@router.get("/v1/agent/alerts", response_model=list[AlertOut])
def list_alerts(
    tenant_id: TenantId,
    db: DbSession,
    unread: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[AlertOut]:
    query = select(AgentAlert).where(AgentAlert.tenant_id == tenant_id)
    if unread:
        query = query.where(AgentAlert.read_at.is_(None))
    query = query.order_by(AgentAlert.created_at.desc()).limit(limit)
    return [AlertOut.model_validate(a, from_attributes=True) for a in db.execute(query).scalars()]


@router.post("/v1/agent/alerts/{alert_id}/read", response_model=AlertOut)
def read_alert(alert_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> AlertOut:
    row = db.scalar(select(AgentAlert).where(AgentAlert.id == alert_id, AgentAlert.tenant_id == tenant_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "alert not found")
    row.read_at = row.read_at or utcnow()
    db.commit()
    return AlertOut.model_validate(row, from_attributes=True)
