"""Usage for quota checks, derived from the jobs table (one source of truth, no counters to drift)."""

import uuid
from dataclasses import replace
from datetime import datetime

from sqlalchemy import and_, case, or_, select
from sqlalchemy.orm import Session

from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Tenant
from video_studio.quotas import PLANS, Decision, Plan, Usage, billing_period_start, charge, check_admission

CREATIVE_RENDER_KIND = "studio_creative_render"
TIMELINE_RENDER_KIND = "timeline_render"
MAGIC_CLIP_KIND = "magic_clip"
LONGFORM_JOB_KIND = "longform"
RESERVED_RENDER_MS = "_reserved_render_ms"


def plan_for(tenant: Tenant, settings: Settings | None = None) -> Plan:
    base = PLANS.get(tenant.plan, PLANS["free"])
    cfg = settings if settings is not None else get_settings()
    plan_key = base.name
    updates: dict[str, object] = {}
    vid_override = getattr(cfg, f"max_video_seconds_{plan_key}", None)
    if vid_override is not None:
        updates["max_video_seconds"] = int(vid_override)
        if base.max_upload_seconds < int(vid_override):
            updates["max_upload_seconds"] = int(vid_override)
    res_override = getattr(cfg, f"max_export_resolution_{plan_key}", None)
    if res_override is not None:
        updates["max_export_resolution"] = res_override
    return replace(base, **updates) if updates else base


def edit_export_limit_ms(tenant: Tenant, settings: Settings) -> int:
    plan = plan_for(tenant)
    if tenant.id in settings.studio_full_length_edit_tenants:
        return plan.max_upload_seconds * 1000
    return plan.max_video_seconds * 1000


def lock_tenant(db: Session, tenant_id: uuid.UUID) -> Tenant:
    """Serialize admissions before project locks while permitting usage foreign-key checks."""
    return db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update(key_share=True)).scalar_one()


def current_usage(
    db: Session,
    tenant: Tenant,
    now: datetime,
    *,
    include_reserved: bool = False,
    exclude_reservation: uuid.UUID | None = None,
) -> Usage:
    anchor = tenant.created_at.day
    start = billing_period_start(now, anchor)
    period_start_dt = datetime.combine(start, datetime.min.time(), tzinfo=now.tzinfo)
    entries = db.execute(
        select(
            Job.id,
            Job.status,
            Job.kind,
            case(
                (
                    Job.kind.in_(
                        (
                            CREATIVE_RENDER_KIND,
                            TIMELINE_RENDER_KIND,
                            MAGIC_CLIP_KIND,
                            LONGFORM_JOB_KIND,
                            "owned_composition",
                            "studio_render",
                        )
                    ),
                    Job.options[RESERVED_RENDER_MS].as_integer(),
                )
            ),
            Job.result,
        ).where(
            Job.tenant_id == tenant.id,
            or_(
                Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                and_(Job.status == JobStatus.SUCCEEDED, Job.finished_at >= period_start_dt),
            ),
        )
    )
    running = reserved = 0
    usage = Usage(period_start=start)
    for job_id, status, kind, reserved_ms, result in entries:
        if status == JobStatus.SUCCEEDED:
            summary = result or {}
            duration_key = (
                "quota_duration_ms" if kind in (CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND) else "duration_ms"
            )
            usage = charge(usage, int(summary.get(duration_key, 0)))
        else:
            running += 1
            if (
                include_reserved
                and job_id != exclude_reservation
                and (
                    kind
                    in (
                        CREATIVE_RENDER_KIND,
                        TIMELINE_RENDER_KIND,
                        MAGIC_CLIP_KIND,
                        LONGFORM_JOB_KIND,
                        "owned_composition",
                    )
                    or (kind == "studio_render" and reserved_ms)
                )
            ):
                usage = charge(usage, reserved_ms or 0)
                reserved += 1
    return Usage(
        period_start=start, render_seconds_used=usage.render_seconds_used, jobs_running=running, jobs_reserved=reserved
    )


def admit(db: Session, tenant_id: uuid.UUID, now: datetime, *, requested_ms: int = 0, renders: bool = True) -> Decision:
    """Lock the tenant row so concurrent requests are admitted one at a time, then decide."""
    from video_studio.billing import active_credit_balance

    tenant = lock_tenant(db, tenant_id)
    topup_bonus_s = active_credit_balance(db, tenant.id, now=now)["bonus_render_seconds"]
    return check_admission(
        plan_for(tenant),
        current_usage(db, tenant, now, include_reserved=True),
        now,
        anchor_day=tenant.created_at.day,
        requested_ms=requested_ms,
        renders=renders,
        bonus_render_seconds=topup_bonus_s,
    )


# Bulk creation (batches, experiments) queues many jobs at once, so it is checked against what the jobs would
# cost, not only against what has been used: a queue-depth cap per plan, and projected render seconds using a
# typical video length.
QUEUE_DEPTH_PER_SLOT = 10
ESTIMATED_VIDEO_SECONDS = 60


def bulk_rejection(
    plan: Plan,
    usage: Usage,
    new_jobs: int,
    *,
    reserved_ms: tuple[int, ...] = (),
    bonus_render_seconds: int = 0,
) -> str | None:
    """Reason to refuse queueing `new_jobs` more jobs, or None when they fit the plan."""
    pending = usage.jobs_running + new_jobs
    if pending > plan.max_concurrent_jobs * QUEUE_DEPTH_PER_SLOT:
        return (
            f"too many queued jobs: {pending} would exceed this plan's limit of "
            f"{plan.max_concurrent_jobs * QUEUE_DEPTH_PER_SLOT}"
        )
    if plan.unlimited_renders:
        return None
    for duration in reserved_ms:
        usage = charge(usage, duration)
    estimated = pending - usage.jobs_reserved - len(reserved_ms)
    estimate = min(plan.max_video_seconds, ESTIMATED_VIDEO_SECONDS)
    effective_limit = plan.monthly_render_seconds + max(0, int(bonus_render_seconds))
    if usage.render_seconds_used + estimated * estimate > effective_limit:
        return "these jobs would exceed the monthly render quota"
    return None
