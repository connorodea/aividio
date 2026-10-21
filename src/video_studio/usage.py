"""Usage for quota checks, derived from the jobs table (one source of truth, no counters to drift)."""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.db import Job, JobStatus, Tenant
from video_studio.quotas import PLANS, Decision, Plan, Usage, billing_period_start, charge, check_admission


def plan_for(tenant: Tenant) -> Plan:
    return PLANS.get(tenant.plan, PLANS["free"])


def current_usage(db: Session, tenant: Tenant, now: datetime) -> Usage:
    anchor = tenant.created_at.day
    start = billing_period_start(now, anchor)
    period_start_dt = datetime.combine(start, datetime.min.time(), tzinfo=now.tzinfo)
    running = db.scalar(select(func.count()).select_from(Job).where(
        Job.tenant_id == tenant.id, Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))) or 0
    usage = Usage(period_start=start, render_seconds_used=0, jobs_running=running)
    results = db.scalars(select(Job.result).where(
        Job.tenant_id == tenant.id, Job.status == JobStatus.SUCCEEDED, Job.finished_at >= period_start_dt))
    for result in results:
        usage = charge(usage, int((result or {}).get("duration_ms", 0)))
    return usage


def admit(db: Session, tenant_id: uuid.UUID, now: datetime) -> Decision:
    """Lock the tenant row so concurrent requests are admitted one at a time, then decide."""
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    return check_admission(plan_for(tenant), current_usage(db, tenant, now), now, anchor_day=tenant.created_at.day)
