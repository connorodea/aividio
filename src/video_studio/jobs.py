"""Job execution with explicit state transitions. Used by the Celery task and by tests."""

import logging
import shutil
import time
import uuid
from contextvars import copy_context
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import and_, func, or_, select, update

from video_studio.config import Settings, get_settings
from video_studio.db import TERMINAL, Job, JobStatus, session_scope, utcnow
from video_studio.pipeline import Cancelled, Providers, run_pipeline
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import ReconcileOutcome, Reservation
from video_studio.render import RenderError
from video_studio.storage import DOWNLOADABLE, available_downloads, job_dir
from video_studio.usage import CREATIVE_RENDER_KIND, LONGFORM_JOB_KIND, MAGIC_CLIP_KIND, TIMELINE_RENDER_KIND

log = logging.getLogger(__name__)


class RetryableJobError(Exception):
    pass


HEARTBEAT_S = 15
STALE_AFTER_S = 90
# Longer than the largest retry countdown in worker.generate (300 s), so a job waiting on its own retry is left alone.
LOST_QUEUED_AFTER_S = 600
# A worker killed mid-job (OOM, host restart) never reaches execute()'s except blocks, and the reaper's fresh Celery
# message starts at retries=0, so Celery's max_retries never applies. Capping claims at max_retries + 1 (the budget a
# ProviderError gets) stops one crashing job from killing a worker every pass and re-running paid stages forever.
WORKER_LOST_ERROR = "the worker stopped while running this job several times; it was not retried again"
DEFER_TIMEOUT_ERROR = "job timed out waiting for a tenant concurrency slot"
DEFER_TIMEOUT_DETAIL = "deferral timeout exceeded"
QUARANTINE_KEY = "_quarantine"
DEFERRED_SINCE_KEY = "_deferred_since"
DEFER_COUNT_KEY = "_defer_count"
DEFERRAL_TIMEOUT_KEY = "_deferral_timeout"


def max_attempts() -> int:
    return get_settings().max_retries + 1


def quarantine_info(job: Job) -> dict | None:
    """Return a clean public copy of a job's quarantine metadata, or None when never quarantined."""
    raw = (job.options or {}).get(QUARANTINE_KEY)
    if not isinstance(raw, dict):
        return None
    return dict(raw)


def is_quarantined(job: Job) -> bool:
    """True while a failed poison-pill job is quarantined in the dead-letter state."""
    info = (job.options or {}).get(QUARANTINE_KEY)
    return bool(job.status == JobStatus.FAILED and isinstance(info, dict) and info.get("quarantined") is True)


def _mark_quarantined(
    job: Job,
    *,
    reason: str = "worker_lost",
    attempts: int,
    error: str,
    now: datetime | None = None,
) -> dict:
    """Attach dead-letter quarantine metadata to `job.options` in place (replacing the dict so SQLAlchemy tracks it)."""
    ts = now or utcnow()
    options = dict(job.options or {})
    prev = options.get(QUARANTINE_KEY) if isinstance(options.get(QUARANTINE_KEY), dict) else {}
    record: dict[str, object] = {
        "quarantined": True,
        "reason": reason,
        "error": error,
        "attempts": attempts,
        "quarantined_at": ts.isoformat(),
        "requeued_count": int(prev.get("requeued_count") or 0),
    }
    if prev.get("last_requeued_at"):
        record["last_requeued_at"] = prev["last_requeued_at"]
    options[QUARANTINE_KEY] = record
    job.options = options
    return record


def _discard_job_artifacts(db, job: Job) -> None:
    if job.kind == "owned_composition":
        from video_studio.studio.owned_composition import discard_unpublished as discard_cut

        discard_cut(db, job, get_settings().data_dir)
    if job.kind == "studio_import" and (job.options or {}).get("_composition"):
        from video_studio.studio.comp_import import discard_unpublished

        discard_unpublished(db, job, get_settings())


def fail_deferred(
    job_id: uuid.UUID,
    *,
    waited_seconds: float | None = None,
    max_seconds: int | None = None,
) -> JobStatus:
    """Fail a QUEUED job cleanly once its deferral window has elapsed so it stops spinning in the broker."""
    from video_studio.observability import audit

    now = utcnow()
    limit_s = max_seconds if max_seconds is not None else get_settings().job_defer_max_seconds
    failed_row = None
    audit_payload: dict[str, object] | None = None
    final_status = JobStatus.FAILED
    with session_scope() as db:
        job = db.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one_or_none()
        if job is None:
            return JobStatus.FAILED
        if job.status != JobStatus.QUEUED:
            return job.status
        options = dict(job.options or {})
        deferred_since_raw = options.get(DEFERRED_SINCE_KEY)
        if waited_seconds is not None:
            waited = max(0.0, float(waited_seconds))
        elif isinstance(deferred_since_raw, str):
            try:
                waited = max(0.0, (now - datetime.fromisoformat(deferred_since_raw)).total_seconds())
            except ValueError:
                waited = float(limit_s)
        else:
            waited = float(limit_s)
        defer_count = int(options.get(DEFER_COUNT_KEY) or 0)
        _discard_job_artifacts(db, job)
        job.status = JobStatus.FAILED
        job.finished_at = now
        job.detail = DEFER_TIMEOUT_DETAIL
        job.error = f"{DEFER_TIMEOUT_ERROR} (waited {int(waited)}s; limit {limit_s}s)"
        options[DEFERRAL_TIMEOUT_KEY] = {
            "code": "job_defer_timeout",
            "reason": "concurrency_starvation",
            "deferred_since": deferred_since_raw if isinstance(deferred_since_raw, str) else now.isoformat(),
            "waited_seconds": int(waited),
            "max_seconds": limit_s,
            "defer_count": defer_count,
        }
        job.options = options
        failed_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
        audit_payload = {
            "job_id": str(job.id),
            "waited_seconds": int(waited),
            "max_seconds": limit_s,
            "defer_count": defer_count,
        }
        final_status = job.status
    if failed_row is not None:
        _emit_update(job_id, {"status": JobStatus.FAILED}, failed_row)
    if audit_payload is not None:
        log.warning(
            "job %s failed: deferral timeout exceeded after %ss (limit %ss)",
            job_id,
            audit_payload["waited_seconds"],
            audit_payload["max_seconds"],
        )
        audit("job.failed_defer_timeout", **audit_payload)
    return final_status


def list_quarantined_jobs(
    db,
    tenant_id: uuid.UUID,
    *,
    limit: int = 20,
    before: datetime | None = None,
) -> list[Job]:
    """Return this tenant's currently quarantined poison-pill jobs, newest first."""
    q = select(Job).where(Job.tenant_id == tenant_id, Job.status == JobStatus.FAILED)
    if before is not None:
        q = q.where(Job.created_at < before)
    rows = db.execute(q.order_by(Job.finished_at.desc(), Job.created_at.desc())).scalars()
    out: list[Job] = []
    for job in rows:
        if is_quarantined(job):
            out.append(job)
            if len(out) >= limit:
                break
    return out


def count_quarantined_jobs(db) -> int:
    """Count currently quarantined failed jobs across all tenants (for Prometheus /metrics)."""
    rows = db.execute(select(Job).where(Job.status == JobStatus.FAILED)).scalars()
    return sum(1 for job in rows if is_quarantined(job))


def requeue_quarantined(
    db,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    reason: str | None = None,
) -> tuple[Job, dict[str, object]]:
    """Reset a tenant-owned quarantined job back to QUEUED with a fresh attempt budget.

    Returns `(job, snapshot)` so the caller can restore quarantine state if broker enqueue fails.
    """
    job = db.execute(
        select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        raise LookupError("job not found")
    if not is_quarantined(job):
        raise ValueError("job is not in dead-letter quarantine")
    if job.purged_at is not None:
        raise ValueError("job files have been purged")

    now = utcnow()
    snapshot: dict[str, object] = {
        "status": job.status,
        "attempts": job.attempts,
        "error": job.error,
        "detail": job.detail,
        "stage": job.stage,
        "progress": job.progress,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "heartbeat_at": job.heartbeat_at,
        "cancel_requested": job.cancel_requested,
        "options": dict(job.options) if isinstance(job.options, dict) else None,
    }

    options = dict(job.options or {})
    prev_q = dict(options.get(QUARANTINE_KEY) or {})
    requeued_count = int(prev_q.get("requeued_count") or 0) + 1
    new_q: dict[str, object] = {
        **prev_q,
        "quarantined": False,
        "requeued_count": requeued_count,
        "last_requeued_at": now.isoformat(),
    }
    if reason:
        new_q["requeue_reason"] = reason
    options[QUARANTINE_KEY] = new_q
    options.pop(DEFERRED_SINCE_KEY, None)
    options.pop(DEFER_COUNT_KEY, None)
    options.pop(DEFERRAL_TIMEOUT_KEY, None)

    job.status = JobStatus.QUEUED
    job.attempts = 0
    job.error = None
    job.detail = "requeued from dead-letter quarantine"
    job.stage = None
    job.progress = 0.0
    job.started_at = None
    job.finished_at = None
    job.heartbeat_at = now
    job.cancel_requested = False
    job.options = options
    db.flush()
    return job, snapshot


def _report_worker_lost(job_ids: list[uuid.UUID], attempts: int | None = None) -> None:
    """Log and audit jobs failed by the attempt cap. Their webhooks fire through the normal terminal-job sweep."""
    from video_studio.observability import audit

    if job_ids:
        with session_scope() as db:
            abandoned = db.scalars(
                select(Job)
                .where(
                    Job.id.in_(job_ids),
                    Job.status == JobStatus.FAILED,
                    or_(
                        and_(Job.kind == "studio_import", Job.options["_composition_digest"].as_string().is_not(None)),
                        and_(
                            Job.kind == "studio_agent_edit",
                            Job.options["_title_card"]["upload_id"].as_string().is_not(None),
                        ),
                    ),
                )
                .with_for_update()
            )
            for job in abandoned:
                if job.kind == "studio_agent_edit":
                    from video_studio.studio.title_card import discard_unpublished
                else:
                    from video_studio.studio.comp_import import discard_unpublished

                discard_unpublished(db, job, get_settings())
    for job_id in job_ids:
        log.error("job %s failed: worker lost on every attempt; quarantined in dead-letter state", job_id)
        used = attempts or max_attempts()
        audit("job.failed_worker_lost", job_id=str(job_id), attempts=used)
        audit("job.quarantined", job_id=str(job_id), reason="worker_lost", attempts=used)


class JobDeferred(Exception):
    """The tenant is at its plan's concurrency limit; try again later without spending a retry."""

    def __init__(self, job_id: str, *, deferred_seconds: float | None = None) -> None:
        super().__init__(job_id)
        self.job_id = job_id
        self.deferred_seconds = deferred_seconds


def claim(job_id: uuid.UUID) -> Job | None:
    """Move a queued (or interrupted running) job to RUNNING. Returns None if nothing to do."""
    return _claim(job_id)


def _claim(job_id: uuid.UUID) -> Job | None:
    from video_studio.observability import audit

    cancelled_row = None
    capped_row = None
    deferred_timeout_row = None
    deferred_timeout_audit = None
    deferred_raise: tuple[str, float] | None = None
    with session_scope() as db:
        job = db.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one_or_none()
        if job is None or job.status in TERMINAL:
            return None
        # A requeued editing job must observe confirmation from its already-started native turn.
        if job.cancel_requested and job.agent_run_id is None:
            _discard_job_artifacts(db, job)
            job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
            cancelled_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
        elif job.kind == "studio_drive_import" and job.stage == "awaiting_drive_upload":
            return None
        elif job.stage in {"awaiting_upload", "receiving_upload"} and (job.options or {}).get("_direct_artifact"):
            return None  # The signed PUT publishes the source and dispatches its own message.
        elif (
            job.status == JobStatus.RUNNING
            and job.heartbeat_at is not None
            and (utcnow() - job.heartbeat_at).total_seconds() < STALE_AFTER_S
        ):
            return None  # another worker is alive and working on it (e.g. a late broker redelivery)
        else:
            capped = job.attempts >= max_attempts()
            if capped:
                # Every allowed run already started and none finished: a redelivered message or a reaper re-queue.
                now = utcnow()
                job.status, job.finished_at = JobStatus.FAILED, now
                job.error = job.error or WORKER_LOST_ERROR
                job.detail = "attempt limit reached"
                attempts = job.attempts
                _mark_quarantined(job, reason="worker_lost", attempts=attempts, error=job.error, now=now)
                if job.kind == "owned_composition":
                    from video_studio.studio.owned_composition import discard_unpublished as discard_cut

                    discard_cut(db, job, get_settings().data_dir)
                capped_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
            else:
                if job.status == JobStatus.QUEUED:
                    from video_studio.db import Tenant
                    from video_studio.usage import plan_for

                    tenant = db.execute(select(Tenant).where(Tenant.id == job.tenant_id).with_for_update()).scalar_one()
                    running = (
                        db.scalar(
                            select(func.count())
                            .select_from(Job)
                            .where(Job.tenant_id == job.tenant_id, Job.status == JobStatus.RUNNING)
                        )
                        or 0
                    )
                    if running >= plan_for(tenant).max_concurrent_jobs:
                        now = utcnow()
                        max_defer_s = get_settings().job_defer_max_seconds
                        options = dict(job.options or {})
                        deferred_since_raw = options.get(DEFERRED_SINCE_KEY)
                        if isinstance(deferred_since_raw, str):
                            try:
                                deferred_since = datetime.fromisoformat(deferred_since_raw)
                            except ValueError:
                                deferred_since = now
                                options[DEFERRED_SINCE_KEY] = now.isoformat()
                        else:
                            deferred_since = now
                            options[DEFERRED_SINCE_KEY] = now.isoformat()
                        waited = max(0.0, (now - deferred_since).total_seconds())
                        defer_count = int(options.get(DEFER_COUNT_KEY) or 0) + 1
                        options[DEFER_COUNT_KEY] = defer_count
                        if waited >= max_defer_s:
                            _discard_job_artifacts(db, job)
                            job.status = JobStatus.FAILED
                            job.finished_at = now
                            job.detail = DEFER_TIMEOUT_DETAIL
                            job.error = f"{DEFER_TIMEOUT_ERROR} (waited {int(waited)}s; limit {max_defer_s}s)"
                            options[DEFERRAL_TIMEOUT_KEY] = {
                                "code": "job_defer_timeout",
                                "reason": "concurrency_starvation",
                                "deferred_since": deferred_since.isoformat(),
                                "waited_seconds": int(waited),
                                "max_seconds": max_defer_s,
                                "defer_count": defer_count,
                            }
                            job.options = options
                            deferred_timeout_row = (
                                job.status,
                                job.stage,
                                job.progress,
                                job.detail,
                                job.error,
                                job.result,
                            )
                            deferred_timeout_audit = {
                                "job_id": str(job.id),
                                "waited_seconds": int(waited),
                                "max_seconds": max_defer_s,
                                "defer_count": defer_count,
                            }
                        else:
                            # Persist heartbeat_at + deferral window in one committed tx before raising JobDeferred.
                            job.options = options
                            job.heartbeat_at = now
                            deferred_raise = (str(job_id), waited)
                if deferred_raise is None and deferred_timeout_row is None:
                    now = utcnow()
                    if isinstance(job.options, dict) and DEFERRED_SINCE_KEY in job.options:
                        options = dict(job.options)
                        options.pop(DEFERRED_SINCE_KEY, None)
                        job.options = options
                    job.status = JobStatus.RUNNING
                    job.heartbeat_at = now
                    job.attempts += 1
                    job.started_at = job.started_at or now
                    job.error = None
                    db.flush()
                    db.expunge(job)
    if cancelled_row is not None:
        _emit_update(job_id, {"status": JobStatus.CANCELLED}, cancelled_row)
        return None
    if capped_row is not None:
        _emit_update(job_id, {"status": JobStatus.FAILED}, capped_row)
        _report_worker_lost([job_id], attempts)
        return None
    if deferred_timeout_row is not None:
        _emit_update(job_id, {"status": JobStatus.FAILED}, deferred_timeout_row)
        if deferred_timeout_audit is not None:
            log.warning(
                "job %s failed: deferral timeout exceeded after %ss (limit %ss)",
                job_id,
                deferred_timeout_audit["waited_seconds"],
                deferred_timeout_audit["max_seconds"],
            )
            audit("job.failed_defer_timeout", **deferred_timeout_audit)
        return None
    if deferred_raise is not None:
        from video_studio.observability_metrics import record_job_deferred

        record_job_deferred()
        raise JobDeferred(deferred_raise[0], deferred_seconds=deferred_raise[1])
    _emit_update(
        job_id,
        {"status": JobStatus.RUNNING},
        (job.status, job.stage, job.progress, job.detail, job.error, job.result),
    )
    return job


def reap_stale(stale_after_s: int = STALE_AFTER_S) -> list[uuid.UUID]:
    """Re-queue RUNNING jobs whose worker stopped heart-beating (crash, OOM kill, host restart).

    A job that already used every attempt is marked FAILED instead and is not returned, so no new message is sent.

    The UPDATE is atomic, so several workers reaping at once never re-queue the same job twice.
    """
    from datetime import timedelta

    cutoff = utcnow() - timedelta(seconds=stale_after_s)
    limit = max_attempts()
    with session_scope() as db:
        from video_studio.studio.owned_composition import discard_unpublished

        pending_cleanup = (
            select(Job)
            .where(
                Job.kind == "owned_composition",
                Job.status.in_((JobStatus.FAILED, JobStatus.CANCELLED)),
                Job.options["_cleanup_pending"].as_boolean().is_(True),
            )
            .with_for_update(skip_locked=True)
        )
        for job in db.scalars(pending_cleanup):
            discard_unpublished(db, job, get_settings().data_dir)
        now = utcnow()
        stale = or_(Job.heartbeat_at < cutoff, and_(Job.heartbeat_at.is_(None), Job.started_at < cutoff))
        failed = db.execute(
            update(Job)
            .where(Job.status == JobStatus.RUNNING, stale, Job.attempts >= limit)
            .values(
                status=JobStatus.FAILED,
                error=WORKER_LOST_ERROR,
                detail="attempt limit reached",
                finished_at=now,
            )
            .returning(Job.id)
        ).all()
        if failed:
            for job in db.scalars(select(Job).where(Job.id.in_([r[0] for r in failed]))):
                _mark_quarantined(job, reason="worker_lost", attempts=job.attempts, error=WORKER_LOST_ERROR, now=now)
                if job.kind == "owned_composition":
                    discard_unpublished(db, job, get_settings().data_dir)
        rows = db.execute(
            update(Job)
            .where(Job.status == JobStatus.RUNNING, stale)
            .values(status=JobStatus.QUEUED, detail="worker lost; re-queued", heartbeat_at=utcnow())
            .returning(Job.id)
        ).all()
    _report_worker_lost([r[0] for r in failed])
    for r in failed:
        _publish_terminal(r[0], JobStatus.FAILED, detail="attempt limit reached", error=WORKER_LOST_ERROR)
    ids = [r[0] for r in rows]
    for jid in ids:
        _publish_terminal(jid, JobStatus.QUEUED, detail="worker lost; re-queued")
    if ids:
        log.warning("re-queued %d stale running job(s): %s", len(ids), ", ".join(str(i)[:8] for i in ids))
    return ids


def requeue_lost(lost_after_s: int = LOST_QUEUED_AFTER_S) -> list[uuid.UUID]:
    """Find QUEUED jobs that no worker has touched for lost_after_s: their broker message is probably gone.

    Redis restarted, or the message was dropped between commit and delivery. A worker can't see the queue's contents,
    so this can also pick a job that is only waiting behind a long backlog. That is safe: claim() lets one message win
    and the other does nothing. Stamping heartbeat_at in the UPDATE limits each job to one extra message per window,
    however many workers run this pass.
    """
    from datetime import timedelta

    cutoff = utcnow() - timedelta(seconds=lost_after_s)
    with session_scope() as db:
        from video_studio.direct_upload import expire_waiting_uploads
        from video_studio.studio.drive_put import expire_waiting

        expire_waiting_uploads(db)
        expire_waiting(db)
        rows = db.execute(
            update(Job)
            .where(
                Job.status == JobStatus.QUEUED,
                func.coalesce(Job.heartbeat_at, Job.created_at) < cutoff,
                func.coalesce(Job.stage, "") != "awaiting_drive_upload",
                or_(
                    Job.kind != "studio_import",
                    Job.options["_direct_artifact"].as_string().is_(None),
                    func.coalesce(Job.stage, "").not_in(("awaiting_upload", "receiving_upload")),
                ),
            )
            .values(heartbeat_at=utcnow())
            .returning(Job.id)
        ).all()
    ids = [r[0] for r in rows]
    if ids:
        log.warning(
            "re-sent %d queued job(s) with no sign of a message: %s", len(ids), ", ".join(str(i)[:8] for i in ids)
        )
    return ids


class _Heartbeat:
    """Background thread stamping heartbeat_at while a job runs, independent of progress callbacks."""

    def __init__(self, job_id: uuid.UUID, attempt: int | None = None) -> None:
        import threading

        self._attempt = attempt

        self._job_id, self._stop = job_id, threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{job_id}", daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            try:
                if self._attempt is None:
                    _set(self._job_id, heartbeat_at=utcnow())
                else:
                    with session_scope() as db:
                        db.execute(
                            update(Job)
                            .where(
                                Job.id == self._job_id, Job.status == JobStatus.RUNNING, Job.attempts == self._attempt
                            )
                            .values(heartbeat_at=utcnow())
                        )
            except Exception:  # a missed beat is harmless; the next one retries
                log.warning("heartbeat failed for %s", self._job_id, exc_info=True)

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


_EVENT_KEYS = frozenset({"status", "stage", "progress", "detail"})


def _emit_update(job_id: uuid.UUID, values: dict[str, object], row: tuple) -> None:
    """Publish a committed job state update to Redis SSE stream/pub-sub and opt-in stage webhooks."""
    from video_studio.job_events import publish_job_event

    row_status, row_stage, row_progress, row_detail, row_error, row_result = row
    status_str = row_status.value if isinstance(row_status, JobStatus) else str(row_status)
    if "status" in values:
        event = f"job.{status_str}"
    elif "stage" in values and values["stage"] is not None:
        event = "job.stage"
    else:
        event = "job.progress"
    progress_val = float(row_progress or 0.0)
    publish_job_event(
        job_id,
        event,
        status=status_str,
        stage=row_stage,
        progress=progress_val,
        detail=row_detail,
        error=row_error,
        result=row_result,
    )
    if event == "job.stage" and row_stage:
        from video_studio.webhooks import enqueue_stage_webhook

        enqueue_stage_webhook(
            job_id,
            str(row_stage),
            get_settings(),
            progress=progress_val,
            detail=row_detail,
        )


def _publish_terminal(
    job_id: uuid.UUID,
    status: JobStatus,
    *,
    stage: str | None = None,
    progress: float = 0.0,
    detail: str | None = None,
    error: str | None = None,
    result: dict | None = None,
) -> None:
    from video_studio.job_events import publish_job_event

    publish_job_event(
        job_id,
        f"job.{status.value}",
        status=status.value,
        stage=stage,
        progress=progress,
        detail=detail,
        error=error,
        result=result,
    )


def _set(job_id: uuid.UUID, **values: object) -> None:
    if not _EVENT_KEYS.intersection(values):
        with session_scope() as db:
            db.execute(update(Job).where(Job.id == job_id).values(**values))
        return
    with session_scope() as db:
        row = db.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(**values)
            .returning(Job.status, Job.stage, Job.progress, Job.detail, Job.error, Job.result)
        ).one_or_none()
    if row is not None:
        _emit_update(job_id, values, row)


def _cancel_requested(job_id: uuid.UUID) -> bool:
    with session_scope() as db:
        return bool(db.scalar(select(Job.cancel_requested).where(Job.id == job_id)))


def _max_duration_ms(tenant_id: uuid.UUID, edit_settings: Settings | None = None) -> int:
    from video_studio.db import Tenant
    from video_studio.usage import edit_export_limit_ms, plan_for

    with session_scope() as db:
        tenant = db.get_one(Tenant, tenant_id)
        return (
            edit_export_limit_ms(tenant, edit_settings) if edit_settings else plan_for(tenant).max_video_seconds * 1000
        )


def _run_dub_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Dub an existing finished video job into a target language using the shared job pipeline."""
    import json

    from video_studio.dubbing import ConsentAttestation, DubOptions, DubSegment, run_dub_pipeline
    from video_studio.pipeline import build_script_provider

    req_path = directory / "dub_request.json"
    if not req_path.is_file():
        raise RenderError("dubbing request metadata is missing")
    req = json.loads(req_path.read_text(encoding="utf-8"))
    parent_id = uuid.UUID(req["parent_job_id"])
    source_video = job_dir(settings.data_dir, job.tenant_id, parent_id) / "output.mp4"
    if not source_video.is_file():
        raise RenderError("source job video is no longer available")
    opts_raw = req["options"]
    att_raw = opts_raw.get("consent_attestation")
    att = ConsentAttestation.model_validate(att_raw) if att_raw else None
    options = DubOptions(
        language=opts_raw["language"],
        voice=opts_raw.get("voice"),
        speed=float(opts_raw.get("speed", 1.0)),
        min_speed=float(opts_raw.get("min_speed", 0.85)),
        max_speed=float(opts_raw.get("max_speed", 1.4)),
        preserve_background=opts_raw.get("preserve_background", "auto"),
        include_original_audio=bool(opts_raw.get("include_original_audio", True)),
        voice_match=bool(opts_raw.get("voice_match", False)),
        consent_attestation=att,
        burn_subtitles=bool(opts_raw.get("burn_subtitles", False)),
    )
    segments = [DubSegment(**s) for s in req["segments"]]
    script_provider = None
    if settings.script_provider != "deterministic":
        try:
            script_provider = build_script_provider(settings)
        except Exception:
            script_provider = None
    result = run_dub_pipeline(
        source_video,
        segments,
        directory,
        settings,
        options,
        script_provider=script_provider,
        on_stage=lambda s: _set(job.id, stage=s),
        on_progress=on_progress,
    )
    return result.to_summary()


def _run_magic_clip_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Render one vertical captioned Short child job created by POST /v1/clips."""
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import source_path
    from video_studio.magic_clips import (
        MagicClipsError,
        MagicClipsValidationError,
        render_magic_clip_job,
    )

    spec = (job.options or {}).get("magic_clip")
    if not isinstance(spec, dict) or job.source_upload_id is None or job.batch_id is None:
        raise RenderError("magic clip job metadata is missing")
    with session_scope() as db:
        upload = db.get(Upload, job.source_upload_id)
        if (
            upload is None
            or upload.tenant_id != job.tenant_id
            or upload.deleted_at is not None
            or upload.status != UploadStatus.READY
        ):
            raise RenderError("the uploaded video is no longer available")
    source = source_path(settings.data_dir, job.tenant_id, job.source_upload_id)
    if not source.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(job.tenant_id, job.source_upload_id), source)
    if not source.exists():
        raise RenderError("the uploaded video file is missing")
    try:
        return render_magic_clip_job(
            storage_root=settings.data_dir,
            tenant_id=job.tenant_id,
            job_id=job.id,
            upload_id=job.source_upload_id,
            batch_id=job.batch_id,
            spec=spec,
            timeout_s=settings.render_timeout_s,
            on_stage=lambda s: _set(job.id, stage=s),
            is_cancelled=lambda: _cancel_requested(job.id),
            on_progress=on_progress,
        )
    except (MagicClipsError, MagicClipsValidationError, KeyError, ValueError) as exc:
        raise RenderError(str(exc)) from exc


def _run_source_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Ingest a multimodal source (article URL, PDF upload, social post, audio upload) and render a 9:16 MP4."""
    from video_studio.ingest import source_path
    from video_studio.source_inputs import (
        AudioUploadSource,
        PdfUploadSource,
        SourceInputError,
        SourceInputNotFoundError,
        SourceInputValidationError,
        parse_source_input,
        render_source_input_to_video,
    )
    from video_studio.templates import get_template

    raw_source = (job.options or {}).get("source")
    if not raw_source:
        raise RenderError("source job is missing source specification")
    try:
        spec = parse_source_input(raw_source)
    except Exception as exc:
        raise RenderError(f"invalid source specification: {exc}") from exc

    if isinstance(spec, (PdfUploadSource, AudioUploadSource)) and settings.storage_backend == "s3":
        uid = uuid.UUID(spec.upload_id)
        local_src = source_path(settings.data_dir, job.tenant_id, uid)
        if not local_src.exists():
            from video_studio.objectstore import from_settings, upload_key

            from_settings(settings).get_file(upload_key(job.tenant_id, uid), local_src)

    template = get_template(job.template)
    try:
        with session_scope() as db:
            res = render_source_input_to_video(
                spec,
                job_dir=directory,
                storage_root=settings.data_dir,
                db=db,
                tenant_id=job.tenant_id,
                timeout_s=settings.render_timeout_s,
                max_duration_ms=_max_duration_ms(job.tenant_id),
                caption_style=template.caption_style,
                on_stage=lambda s: _set(job.id, stage=s),
                on_progress=on_progress,
            )
    except (SourceInputError, SourceInputValidationError, SourceInputNotFoundError) as exc:
        raise RenderError(str(exc)) from exc

    return {
        "kind": "source",
        "source_kind": res.input_kind,
        "title": res.plan.title,
        "duration_ms": res.verify_summary["duration_ms"],
        "size_bytes": res.output_mp4.stat().st_size,
        "width": res.verify_summary["width"],
        "height": res.verify_summary["height"],
        "fps": res.timeline.fps,
        "scene_count": len(res.plan.scenes),
        "motifs": [s.motif for s in res.plan.scenes],
        "verify": res.verify_summary,
    }


def _run_transcript_cut_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Render a frame-synced cut child job from an uploaded video's transcript (VS-08-001, VS-08-002)."""
    import json
    from dataclasses import asdict

    from video_studio import caption_styles as cs
    from video_studio.captions import Cue, to_srt, to_vtt
    from video_studio.db import Upload, UploadStatus
    from video_studio.edit_ops import Word
    from video_studio.ingest import source_path
    from video_studio.pipeline import _sha256
    from video_studio.render import verify_output
    from video_studio.transcript import build_transcript
    from video_studio.transcript_cuts import (
        FillerConfig,
        TranscriptCutError,
        TranscriptCutRequest,
        build_cut_timeline_model,
        plan_transcript_cuts,
        render_transcript_cut_video,
    )

    if job.source_upload_id is None:
        raise RenderError("transcript cut job is missing source_upload_id")
    with session_scope() as db:
        upload = db.get(Upload, job.source_upload_id)
        if upload is None or upload.tenant_id != job.tenant_id or upload.status != UploadStatus.READY:
            raise RenderError("the uploaded video is no longer available")
        source_sha = upload.sha256 or ""
    source = source_path(settings.data_dir, job.tenant_id, job.source_upload_id)
    if not source.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(job.tenant_id, job.source_upload_id), source)
    if not source.exists():
        raise RenderError("the uploaded video file is missing")

    req_path = directory / "cut_request.json"
    if req_path.is_file():
        req_raw = json.loads(req_path.read_text(encoding="utf-8"))
    else:
        req_raw = dict((job.options or {}).get("transcript_cut") or {})
    if not req_raw:
        raise RenderError("transcript cut request metadata is missing")

    words_path = directory / "words.json"
    media_path = directory / "media.json"
    if not words_path.is_file() or not media_path.is_file():
        raise RenderError("source transcript artifacts are missing for this cut job")

    raw_words = json.loads(words_path.read_text(encoding="utf-8"))
    words = [Word(str(w["text"]), int(w["start_ms"]), int(w["end_ms"])) for w in raw_words.get("words", [])]
    language = str(req_raw.get("language") or raw_words.get("language") or "en")
    media = json.loads(media_path.read_text(encoding="utf-8"))
    source_duration_ms = int(media["duration_ms"])
    silences_path = directory / "silences.json"
    silences = (
        [(int(a), int(b)) for a, b in json.loads(silences_path.read_text(encoding="utf-8"))]
        if silences_path.is_file()
        else []
    )

    _set(job.id, stage="cut")
    on_progress(0.15, "cut: planning frame-synced transcript cuts")
    filler_cfg = FillerConfig(
        language=str(req_raw.get("filler_language") or language),
        extra_fillers=tuple(req_raw.get("filler_words") or ()),
        replace_defaults=bool(req_raw.get("replace_default_fillers", False)),
        max_phrase_gap_ms=int(req_raw.get("max_phrase_gap_ms", 300)),
    )
    fps = int(req_raw.get("fps") or 30)
    cut_req = TranscriptCutRequest(
        language=language,
        remove_fillers=bool(req_raw.get("remove_fillers", False)),
        filler_config=filler_cfg,
        remove_retakes=bool(req_raw.get("remove_retakes", False)),
        remove_silences=bool(req_raw.get("remove_silences", False)),
        min_silence_ms=int(req_raw.get("min_silence_ms", 400)),
        keep_pad_ms=int(req_raw.get("keep_pad_ms", 80)),
        deleted_word_indices=tuple(int(i) for i in (req_raw.get("deleted_word_indices") or ())),
        deleted_time_ranges_ms=tuple((int(a), int(b)) for a, b in (req_raw.get("deleted_time_ranges_ms") or ())),
        fps=fps,
        max_caption_words=int(req_raw.get("max_caption_words", 5)),
        max_caption_gap_ms=int(req_raw.get("max_caption_gap_ms", 450)),
    )
    try:
        plan = plan_transcript_cuts(words, source_duration_ms, silences=silences, request=cut_req)
    except ValueError as exc:
        raise RenderError(f"invalid transcript cut plan: {exc}") from exc

    (directory / "edl.json").write_text(json.dumps(plan.edl.to_json(), indent=2, sort_keys=True), encoding="utf-8")

    _set(job.id, stage="render")
    on_progress(0.45, "render: cutting video and audio at frame boundaries")
    style_id = req_raw.get("style")
    cap_style = cs.get_style(style_id).caption_style if style_id and cs.is_known_style(style_id) else None
    out = directory / "output.mp4"
    try:
        report = render_transcript_cut_video(
            source,
            out,
            plan,
            burn_captions=bool(req_raw.get("burn_captions", True)),
            caption_style=cap_style,
            width=1080,
            height=1920,
            fps=plan.fps,
            timeout_s=settings.render_timeout_s,
        )
    except TranscriptCutError as exc:
        raise RenderError(str(exc)) from exc

    on_progress(0.85, "render: writing timeline and synced captions")
    tl = build_cut_timeline_model(
        plan,
        source_asset_path="output.mp4",
        source_sha256=source_sha or _sha256(source),
        width=report.width,
        height=report.height,
        fps=report.fps,
        caption_style=cap_style,
    )
    (directory / "timeline.json").write_text(json.dumps(tl.model_dump(mode="json"), indent=2, sort_keys=True))

    cues = [Cue(c.text, c.start_ms, c.duration_ms) for c in plan.captions]
    (directory / "captions.srt").write_text(to_srt(cues), encoding="utf-8")
    (directory / "captions.vtt").write_text(to_vtt(cues), encoding="utf-8")
    (directory / "captions.json").write_text(
        json.dumps(
            {
                "style": style_id or job.template,
                "hook": None,
                "hook_template": None,
                "pages": [
                    {
                        "words": [
                            {"text": w.text, "start_ms": w.start_ms, "end_ms": w.end_ms} for w in (c.words or [])
                        ],
                        "start_ms": c.start_ms,
                        "end_ms": c.start_ms + c.duration_ms,
                    }
                    for c in plan.captions
                ],
                "zooms": [],
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (directory / "transcript.json").write_text(
        json.dumps(build_transcript(language, list(plan.kept_words_output)), indent=2, sort_keys=True),
        encoding="utf-8",
    )

    summary = verify_output(out, tl)
    summary.update(
        {
            "sha256": _sha256(out),
            "kind": "transcript_cut",
            "source_job_id": str(job.source_job_id) if job.source_job_id else None,
            "language": language,
            "captions": len(plan.captions),
            "words": len(plan.kept_words_output),
            "source_duration_ms": report.before_duration_ms,
            "before_duration_ms": report.before_duration_ms,
            "after_duration_ms": report.after_duration_ms,
            "removed_ms": plan.removed_duration_ms,
            "removed_duration_ms": plan.removed_duration_ms,
            "av_sync_drift_ms": report.av_sync_drift_ms,
            "max_boundary_drift_ms": plan.max_boundary_drift_ms,
            "cuts": max(0, report.segments_kept - 1),
            "segments_kept": report.segments_kept,
            "removals_count": report.removals_count,
            "kept_words": [asdict(w) for w in plan.kept_words_output],
        }
    )
    (directory / "verify.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    on_progress(1.0, "verified")
    return summary


def _words_to_captions(words: list, max_words: int = 4) -> list:
    from video_studio.timeline import Caption, CaptionWord

    cues: list[Caption] = []
    for i in range(0, len(words), max_words):
        chunk = words[i : i + max_words]
        if not chunk:
            continue
        start_ms = int(chunk[0].start_ms)
        end_ms = max(start_ms + 1, int(chunk[-1].end_ms))
        text = " ".join(w.text for w in chunk).strip()[:200]
        if not text:
            continue
        cues.append(
            Caption(
                text=text,
                start_ms=start_ms,
                duration_ms=end_ms - start_ms,
                words=[
                    CaptionWord(
                        text=w.text[:100],
                        start_ms=int(w.start_ms),
                        end_ms=max(int(w.start_ms) + 1, int(w.end_ms)),
                    )
                    for w in chunk
                    if w.text.strip()
                ],
            )
        )
    return cues


def _run_broll_compose_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Auto/manual multi-layout B-roll compositing over an uploaded talking-head video (VS-08-003)."""
    from video_studio import broll
    from video_studio.broll_compositor import (
        BrollCompositorError,
        BrollResourceNotFoundError,
        BrollValidationError,
        render_uploaded_footage_with_broll,
    )
    from video_studio.captions import Cue, to_srt, to_vtt
    from video_studio.edit_ops import Word
    from video_studio.ingest import source_path
    from video_studio.timeline import Caption

    if job.source_upload_id is None:
        raise RenderError("broll_compose job requires a source upload")

    opts = job.options or {}
    frequency = int(opts.get("frequency", 40))
    default_layout = str(opts.get("default_layout", "cover"))
    layout_cycle = opts.get("layout_cycle")
    slot_ms = int(opts.get("slot_ms", 2400))
    manual_inserts = list(opts.get("manual_inserts") or [])
    words = [Word(str(w["text"]), int(w["start_ms"]), int(w["end_ms"])) for w in (opts.get("words") or [])]
    raw_captions = opts.get("captions")
    burn_captions = bool(opts.get("burn_captions", True))
    enable_procedural_fallback = bool(opts.get("enable_procedural_fallback", True))
    width = int(opts.get("width", 1080))
    height = int(opts.get("height", 1920))
    fps = int(opts.get("fps", 30))

    # Materialize source and explicit asset uploads from S3 if configured.
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        store = from_settings(settings)
        uids = [job.source_upload_id]
        for ins in manual_inserts:
            if isinstance(ins, dict) and ins.get("asset_upload_id"):
                uids.append(uuid.UUID(str(ins["asset_upload_id"])))
        for uid in uids:
            local = source_path(settings.data_dir, job.tenant_id, uid)
            if not local.exists():
                store.get_file(upload_key(job.tenant_id, uid), local)

    _set(job.id, stage="plan")
    on_progress(0.15, "planning B-roll inserts")

    if not words and frequency > 0:
        try:
            from video_studio.caption_pipeline import (
                extract_audio,
                load_speech_model,
                whisper_transcriber,
            )

            load_speech_model(settings)
            work_dir = directory / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            src = source_path(settings.data_dir, job.tenant_id, job.source_upload_id)
            with session_scope() as db:
                from video_studio.db import Upload

                up = db.get(Upload, job.source_upload_id)
                container = up.container if up and up.container else "mov"
                dur_s = (up.duration_ms / 1000.0) if up and up.duration_ms else 600.0
            wav = extract_audio(src, container, work_dir / "audio.wav", timeout_s=120, limit_s=dur_s)
            transcribe = whisper_transcriber(settings)
            words, _lang = transcribe(wav, None, False)
        except Exception as exc:  # noqa: BLE001 - fall back to manual inserts if present, else fail clearly
            if not manual_inserts:
                raise RenderError(
                    "automatic B-roll requires transcript words or the speech recognition (asr) extra"
                ) from exc
            log.warning("job %s: transcription unavailable for auto B-roll; using manual inserts only", job.id)

    captions: list[Caption] | None
    if raw_captions is not None:
        captions = [Caption.model_validate(c) for c in raw_captions]
    elif burn_captions and words:
        captions = _words_to_captions(words)
    else:
        captions = None

    _set(job.id, stage="render")
    on_progress(0.45, "compositing B-roll layers")

    try:
        with session_scope() as db:
            result = render_uploaded_footage_with_broll(
                storage_root=settings.data_dir,
                tenant_id=job.tenant_id,
                job_id=job.id,
                upload_id=job.source_upload_id,
                words=words,
                frequency=frequency,
                default_layout=default_layout,
                layout_cycle=layout_cycle,
                slot_ms=slot_ms,
                manual_inserts=manual_inserts,
                captions=captions,
                session=db,
                stock_fetcher=broll.stock_fetch(settings),
                enable_procedural_fallback=enable_procedural_fallback,
                width=width,
                height=height,
                fps=fps,
            )
    except (BrollResourceNotFoundError, BrollValidationError, BrollCompositorError) as exc:
        raise RenderError(str(exc)) from exc

    cues = [Cue(c.text, c.start_ms, c.duration_ms) for c in result.timeline.captions()]
    (directory / "captions.srt").write_text(to_srt(cues), encoding="utf-8")
    (directory / "captions.vtt").write_text(to_vtt(cues), encoding="utf-8")
    on_progress(1.0, "verified")
    return {
        **result.verification,
        "kind": "broll_compose",
        "broll": len(result.inserts),
    }


def _run_music_video_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Execute a beat-synced, ASR lyric-captioned music video render job (VS-10-010)."""
    from video_studio import music_video as mv
    from video_studio.db import CaptionFont as DbCaptionFont
    from video_studio.db import MusicVideo
    from video_studio.fonts import font_key, font_path
    from video_studio.timeline import CaptionFont

    opts = dict(job.options or {})
    mv_id_raw = opts.get("music_video_id")
    if not mv_id_raw:
        raise RenderError("music_video job is missing music_video_id")
    mv_id = uuid.UUID(str(mv_id_raw))

    with session_scope() as db:
        row = db.execute(
            select(MusicVideo).where(MusicVideo.id == mv_id, MusicVideo.tenant_id == job.tenant_id)
        ).scalar_one_or_none()
        if row is None:
            raise RenderError("music video project no longer exists")
        title = row.title
        audio_media_id = row.audio_media_id
        licensed_track_id = row.licensed_track_id
        stored_analysis = dict(row.beat_analysis or {}) if row.beat_analysis else None
        stored_lyrics = dict(row.lyrics or {}) if row.lyrics else None

    try:
        audio = mv.resolve_audio_source(
            job.tenant_id,
            settings,
            audio_media_id=audio_media_id,
            licensed_track_id=licensed_track_id,
        )
    except mv.MusicVideoError as exc:
        raise RenderError(str(exc)) from exc

    caption_font_obj: CaptionFont | None = None
    caption_font_file: Path | None = None
    font_id = opts.get("caption_font")
    if font_id:
        with session_scope() as db:
            font = db.get(DbCaptionFont, uuid.UUID(str(font_id)))
            if font is not None and font.tenant_id == job.tenant_id:
                path = font_path(settings.data_dir, job.tenant_id, font.id, font.format)
                if not path.exists() and settings.storage_backend == "s3":
                    from video_studio.objectstore import from_settings

                    from_settings(settings).get_file(font_key(job.tenant_id, font.id), path)
                if path.is_file():
                    caption_font_file = path
                    caption_font_obj = CaptionFont(id=str(font.id), name=font.name, path="", sha256=font.sha256)

    try:
        summary, analysis, beat_cuts, lyric_data = mv.render_music_video(
            title=title,
            tenant_id=job.tenant_id,
            job_dir=directory,
            settings=settings,
            audio=audio,
            options=opts,
            beat_analysis=stored_analysis,
            lyrics=stored_lyrics,
            resync_lyrics=bool(opts.get("resync_lyrics", False)),
            caption_font=caption_font_obj,
            caption_font_file=caption_font_file,
            max_duration_ms=_max_duration_ms(job.tenant_id),
            on_stage=lambda s: _set(job.id, stage=s),
            on_progress=on_progress,
            is_cancelled=lambda: _cancel_requested(job.id),
        )
    except mv.MusicVideoError as exc:
        raise RenderError(str(exc)) from exc

    with session_scope() as db:
        row = db.execute(
            select(MusicVideo).where(MusicVideo.id == mv_id, MusicVideo.tenant_id == job.tenant_id)
        ).scalar_one_or_none()
        if row is not None:
            row.beat_analysis = analysis
            row.beat_cuts = beat_cuts
            row.lyrics = lyric_data
            row.updated_at = utcnow()
    return summary


def _run_upload_job(job: Job, settings: Settings, directory, on_progress) -> dict:
    """Caption an uploaded video. The source is read from local storage, or fetched from S3 when missing."""
    from video_studio.asset_library import library_dir
    from video_studio.caption_pipeline import CaptionOptions, run_caption_pipeline
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import source_path
    from video_studio.link_import import lookup_upload_provenance

    with session_scope() as db:
        upload = db.get(Upload, job.source_upload_id)
        if upload is None or upload.tenant_id != job.tenant_id or upload.status != UploadStatus.READY:
            raise RenderError("the uploaded video is no longer available")
        container, sha = upload.container, upload.sha256
        link_prov = lookup_upload_provenance(db, job.tenant_id, job.source_upload_id)
    source_provenance = link_prov[0] if link_prov is not None else None
    provenance_record = link_prov[1] if link_prov is not None else None
    source = source_path(settings.data_dir, job.tenant_id, job.source_upload_id)
    if not source.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(job.tenant_id, job.source_upload_id), source)
    if not source.exists():
        raise RenderError("the uploaded video file is missing")
    return run_caption_pipeline(
        source,
        container,
        sha,
        directory,
        settings,
        CaptionOptions.model_validate(job.options or {}),
        on_stage=lambda s: _set(job.id, stage=s),
        is_cancelled=lambda: _cancel_requested(job.id),
        on_progress=on_progress,
        max_output_ms=_max_duration_ms(job.tenant_id),
        asset_dir=library_dir(settings.data_dir, job.tenant_id),
        source_provenance=source_provenance,
        provenance_record=provenance_record,
    )


def _run_reference_job(job: Job, settings: Settings, on_progress) -> JobStatus:
    from video_studio import reference_service

    def checkpoint() -> None:
        with session_scope() as db:
            state = db.execute(
                select(Job.status, Job.attempts, Job.cancel_requested).where(Job.id == job.id)
            ).one_or_none()
        if state != (JobStatus.RUNNING, job.attempts, False):
            raise Cancelled("reference profiling")

    def stage(name: str, fraction: float) -> None:
        checkpoint()
        _set(job.id, stage=name)
        on_progress(fraction, name)

    try:
        measured, evidence = reference_service.measure_job(job, settings, stage, checkpoint)
    except Cancelled:
        measured, evidence = None, None

    # A cancellation or newer attempt can win before the row lock. The worker holding it is the only publisher.
    with session_scope() as db:
        row = db.scalar(select(Job).where(Job.id == job.id).with_for_update())
        if row is None:
            return JobStatus.CANCELLED
        if row.status != JobStatus.RUNNING or row.attempts != job.attempts:
            return row.status
        if row.cancel_requested or measured is None:
            row.status = JobStatus.CANCELLED
        else:
            row.result = reference_service.persist(job, settings, measured, evidence)
            row.status = JobStatus.SUCCEEDED
            row.stage, row.progress, row.detail = None, 1.0, "done"
        row.options = {"_request_fingerprint": (job.options or {}).get("_request_fingerprint")}
        row.finished_at = utcnow()
        return row.status


def _run_style_from_url_job(job: Job, settings: Settings, on_progress) -> JobStatus:
    from video_studio import style_from_url_service

    def checkpoint() -> None:
        with session_scope() as db:
            state = db.execute(
                select(Job.status, Job.attempts, Job.cancel_requested).where(Job.id == job.id)
            ).one_or_none()
        if state != (JobStatus.RUNNING, job.attempts, False):
            raise Cancelled("style from url")

    def stage_cb(name: str, fraction: float, detail: str) -> None:
        checkpoint()
        _set(job.id, stage=name)
        on_progress(fraction, detail)

    try:
        result = style_from_url_service.execute_style_job(
            job,
            settings,
            stage_cb=stage_cb,
            checkpoint=checkpoint,
        )
    except Cancelled:
        result = None

    with session_scope() as db:
        row = db.scalar(select(Job).where(Job.id == job.id).with_for_update())
        if row is None:
            return JobStatus.CANCELLED
        if row.status != JobStatus.RUNNING or row.attempts != job.attempts:
            return row.status
        if row.cancel_requested or result is None:
            row.status = JobStatus.CANCELLED
        else:
            row.result = result
            row.status = JobStatus.SUCCEEDED
            row.stage, row.progress, row.detail = None, 1.0, "done"
        row.options = {"_request_fingerprint": (job.options or {}).get("_request_fingerprint")}
        row.finished_at = utcnow()
        return row.status


def _run_studio_job(job: Job, settings: Settings, directory, on_progress, *, attempt_fenced: bool = False) -> dict:
    """A job of the agent video-editing API (video_studio.studio.jobs): transcribe, render, clips and so on."""
    from video_studio.studio.jobs import Context, run

    ctx = Context(
        job,
        settings,
        directory,
        (lambda stage: _set_attempt(job, stage=stage)) if attempt_fenced else (lambda s: _set(job.id, stage=s)),
        (lambda: _attempt_inactive(job)) if attempt_fenced else (lambda: _cancel_requested(job.id)),
        on_progress,
        _max_duration_ms(job.tenant_id, settings if job.kind in {"studio_render", "studio_publish"} else None),
    )
    return run(ctx)


def _attempt_conditions(job: Job):
    return (
        Job.id == job.id,
        Job.tenant_id == job.tenant_id,
        Job.status == JobStatus.RUNNING,
        Job.attempts == job.attempts,
    )


def _write_scorecard(job: Job, settings: Settings) -> None:
    """Score a finished video against its template's reference profile (VS-15-007). A failure is logged and leaves no
    scorecard, which keeps the publish gate closed; it never fails the job."""
    from video_studio import scorecard

    try:
        scorecard.compute_for_job(settings.data_dir, job.tenant_id, job.id, reference_profile_id=job.template)
    except Exception:
        log.warning("job %s scorecard failed", job.id, exc_info=True)


def _set_attempt(job: Job, **values: object) -> None:
    if not _EVENT_KEYS.intersection(values):
        with session_scope() as db:
            db.execute(update(Job).where(*_attempt_conditions(job)).values(**values))
        return
    with session_scope() as db:
        row = db.execute(
            update(Job)
            .where(*_attempt_conditions(job))
            .values(**values)
            .returning(Job.status, Job.stage, Job.progress, Job.detail, Job.error, Job.result)
        ).one_or_none()
    if row is not None:
        _emit_update(job.id, values, row)


def _attempt_inactive(job: Job) -> bool:
    with session_scope() as db:
        return db.scalar(select(Job.id).where(*_attempt_conditions(job), Job.cancel_requested.is_(False))) is None


def _run_scoped_studio_job(job: Job, settings: Settings, final_attempt: bool) -> JobStatus:
    """Complete adapter imports and editing turns that publish their own source and result records."""
    status, result, error = JobStatus.SUCCEEDED, None, None
    try:
        root = job_dir(settings.data_dir, job.tenant_id, job.id)
        root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="studio-delivery-", dir=root) as scratch:
            # Storage writes for these jobs occur in their guarded Studio transactions.
            result = _run_studio_job(
                job,
                settings,
                Path(scratch),
                lambda progress, detail: _set_attempt(job, progress=progress, detail=detail[:160]),
                attempt_fenced=True,
            )
    except Cancelled:
        status = JobStatus.CANCELLED
    except (ProviderError, RenderError, OSError) as exc:
        retryable = getattr(exc, "retryable", isinstance(exc, OSError))
        status = JobStatus.QUEUED if retryable and not final_attempt else JobStatus.FAILED
        error = str(exc)[:2000]
    except Exception:
        log.exception("Studio delivery failed for job %s", job.id)
        status, error = JobStatus.FAILED, "The Studio job failed."

    final_row = None
    with session_scope() as db:
        active = db.scalar(select(Job).where(Job.id == job.id, Job.tenant_id == job.tenant_id).with_for_update())
        if active is None:
            return JobStatus.FAILED
        if active.attempts != job.attempts or active.status != JobStatus.RUNNING:
            return active.status
        if active.cancel_requested and (
            job.kind in (CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND)
            or (job.kind == "studio_render" and (job.options or {}).get("named_composition_id"))
        ):
            status, error = JobStatus.CANCELLED, None
        active.status, active.error = status, error
        if status != JobStatus.QUEUED:
            active.finished_at = utcnow()
        if status == JobStatus.SUCCEEDED:
            active.result, active.stage, active.progress, active.detail = result, None, 1.0, "done"
        final_row = (active.status, active.stage, active.progress, active.detail, active.error, active.result)
    if final_row is not None:
        _emit_update(job.id, {"status": status}, final_row)
    if status == JobStatus.QUEUED:
        raise RetryableJobError(error)
    return status


def _voiceover(job: Job, settings: Settings):
    """The job's voiceover upload, read from local storage or fetched from S3 when missing; None without one."""
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import is_audio, source_path
    from video_studio.voiceover import Voiceover

    upload_id = (job.options or {}).get("voiceover_upload_id")
    if not upload_id:
        return None
    upload_id = uuid.UUID(upload_id)
    with session_scope() as db:
        upload = db.get(Upload, upload_id)
        if (
            upload is None
            or upload.tenant_id != job.tenant_id
            or upload.status != UploadStatus.READY
            or not is_audio(upload.filename)
        ):
            raise RenderError("the voiceover upload is no longer available")
        container, duration_ms, sha = upload.container, upload.duration_ms, upload.sha256
    path = source_path(settings.data_dir, job.tenant_id, upload_id)
    if not path.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, upload_key

        from_settings(settings).get_file(upload_key(job.tenant_id, upload_id), path)
    if not path.exists():
        raise RenderError("the voiceover file is missing")
    return Voiceover(str(upload_id), path, container, duration_ms, sha)


def _partial(directory) -> dict | None:
    """A failed director job keeps its stage list and gate scores so the dashboard can show where it stopped."""
    import json

    summary = directory / "director" / "summary.json"
    try:
        return {"director": json.loads(summary.read_text())} if summary.is_file() else None
    except (OSError, ValueError):
        return None


def _job_providers(
    settings: Settings,
    template,
    tenant_id: uuid.UUID,
    opts: dict,
    *,
    job_id: uuid.UUID | None = None,
) -> Providers:
    """Providers for a topic job. A Voicebox or tenant custom voice narrates with that exact voice."""
    from video_studio import voice_cloning
    from video_studio.pipeline import build_providers
    from video_studio.visual_styles import resolve_visual_style_from_options
    from video_studio.voicebox import PREFIX, tts_for_job

    voice, speed, visuals = opts.get("voice"), opts.get("speed"), opts.get("visuals")
    visual_style = resolve_visual_style_from_options(opts)
    quality_tier = opts.get("quality_tier")
    is_voicebox = isinstance(voice, str) and voice.startswith(PREFIX)
    is_custom = isinstance(voice, str) and voice.startswith(voice_cloning.CUSTOM_PREFIX)
    if not (is_voicebox or is_custom):
        providers = build_providers(
            settings,
            template,
            voice=voice,
            speed=speed,
            visuals=visuals,
            tenant_id=tenant_id,
            job_id=job_id,
            visual_style=visual_style,
            quality_tier=quality_tier,
        )
    else:
        from dataclasses import replace

        if is_custom:
            tts = voice_cloning.tts_for_job(settings, tenant_id, voice, speed)
        else:
            tts = tts_for_job(settings, tenant_id, voice, speed)
        providers = build_providers(
            settings,
            template,
            visuals=visuals,
            tenant_id=tenant_id,
            job_id=job_id,
            visual_style=visual_style,
            quality_tier=quality_tier,
        )
        director = providers.director
        if director is not None:
            director = replace(director, tts=lambda _voice, _speed: tts, voice=None)
        providers = replace(providers, tts=tts, director=director)
    if opts.get("research_mode") == "researched" or opts.get("research_outline"):
        from dataclasses import replace

        from video_studio.research import from_settings as research_from_settings

        r_domain = opts.get("research_domain") or "general"
        researcher = research_from_settings(
            settings,
            tenant_id=tenant_id,
            job_id=job_id,
            force_mode="on",
            domain=r_domain,
        )
        # Chaptered researched scripts run the verified one-shot research pipeline cleanly.
        providers = replace(providers, research=researcher, director=None)
    return providers


def _with_custom_script(providers: Providers, text: str, *, longform: bool = False) -> Providers:
    """The user's script replaces the script provider. The director would rewrite it, so it does not run."""
    from dataclasses import replace

    from video_studio.script_text import (
        LONGFORM_MAX_SCRIPT_CHARS,
        LONGFORM_MAX_SENTENCES,
        MAX_SCRIPT_CHARS,
        MAX_SENTENCES,
        CustomScriptProvider,
    )

    return replace(
        providers,
        script=CustomScriptProvider(
            text,
            max_chars=LONGFORM_MAX_SCRIPT_CHARS if longform else MAX_SCRIPT_CHARS,
            max_sentences=LONGFORM_MAX_SENTENCES if longform else MAX_SENTENCES,
        ),
        director=None,
    )


def _run_longform_job(
    job: Job,
    settings: Settings,
    directory: Path,
    on_progress,
    providers: Providers | None = None,
) -> dict:
    """Execute a long-form 16:9 job (chaptered pilot or canonical 16:9 timeline pipeline) under plan limits."""
    import json

    from video_studio.channels import ChannelConfig
    from video_studio.db import Tenant
    from video_studio.longform import (
        LongformPlanRestrictionError,
        LongformValidationError,
        effective_max_duration_s,
        validate_template_and_plan_for_longform,
    )
    from video_studio.longform_pilot import (
        LongformCancelledError,
        LongformPilotBrief,
        build_longform_package,
    )
    from video_studio.pilot import PilotError
    from video_studio.templates import Look, Template
    from video_studio.usage import plan_for

    opts = job.options or {}
    lf = opts.get("longform")
    if not isinstance(lf, dict):
        raise RenderError("longform job metadata is missing")

    with session_scope() as db:
        tenant = db.get_one(Tenant, job.tenant_id)
        plan = plan_for(tenant, settings)

    tpl_raw = opts.get("_longform_template") or opts.get("_custom_template")
    if not isinstance(tpl_raw, dict):
        raise RenderError("longform template snapshot is missing")
    template = Template.model_validate(tpl_raw)

    target_duration_s = lf.get("target_duration_s")
    try:
        outcome = validate_template_and_plan_for_longform(
            template,
            plan,
            origin=str(lf.get("template_origin") or "longform_builtin"),
            requested_orientation=lf.get("orientation"),
            requested_duration_s=int(target_duration_s) if target_duration_s is not None else None,
            require_longform_template=True,
        )
    except (LongformValidationError, LongformPlanRestrictionError) as exc:
        raise RenderError(str(exc)) from exc

    mode = str(lf.get("mode") or "pipeline")
    if mode == "chapters":
        brief_raw = lf.get("brief")
        if not isinstance(brief_raw, dict):
            raise RenderError("chaptered longform job is missing brief")
        brief = LongformPilotBrief.model_validate(brief_raw)
        ch_cfg_raw = lf.get("channel_config") or {
            "audience": "General educational audience",
            "niche": "Long-form explainers",
            "format": "long",
            "duration_s": min(brief.max_duration_s, outcome.effective_max_duration_s),
            "series": [{"key": brief.series, "title": brief.series.replace("-", " ").title()}],
            "calls_to_action": [],
            "disclosures": {"synthetic_media": False, "made_for_kids": False, "description_notice": ""},
        }
        channel_cfg = ChannelConfig.model_validate(ch_cfg_raw)
        fps = int(lf.get("fps") or 30)
        try:
            manifest = build_longform_package(
                channel_cfg,
                brief,
                directory,
                channel_slug=str(lf.get("channel_slug") or "longform"),
                fps=fps,
                timeout_s=settings.render_timeout_s,
                plan=plan,
                is_cancelled=lambda: _cancel_requested(job.id),
                on_progress=on_progress,
            )
        except LongformCancelledError as exc:
            raise Cancelled("longform") from exc
        except PilotError as exc:
            raise RenderError(str(exc)) from exc

        verify_path = directory / "verify.json"
        verify_data = json.loads(verify_path.read_text(encoding="utf-8"))
        verify_data["template"] = template.id
        verify_data["plan"] = plan.name
        verify_data["max_video_seconds"] = plan.max_video_seconds
        verify_data["effective_max_duration_s"] = outcome.effective_max_duration_s
        verify_data["chapter_reuse"] = manifest.get("chapter_reuse", {})
        verify_path.write_text(json.dumps(verify_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return verify_data

    # Canonical timeline/pipeline mode (16:9 long-form template through pipeline.run_pipeline)
    eff_max_ms = effective_max_duration_s(template, plan) * 1000
    if target_duration_s is not None:
        eff_max_ms = min(eff_max_ms, int(target_duration_s) * 1000)

    look = Look(
        transition=opts.get("transition", "auto"),
        effects=opts.get("effects", True),
        music=opts.get("music"),
    )
    active_providers = providers or _job_providers(settings, template, job.tenant_id, opts, job_id=job.id)
    if opts.get("script"):
        active_providers = _with_custom_script(active_providers, opts["script"], longform=True)

    summary = run_pipeline(
        job.topic,
        directory,
        active_providers,
        settings,
        on_stage=lambda s: _set(job.id, stage=s),
        is_cancelled=lambda: _cancel_requested(job.id),
        on_progress=on_progress,
        template=template,
        max_duration_ms=eff_max_ms,
        look=look,
        tenant_id=job.tenant_id,
        job_id=job.id,
    )
    summary["template"] = template.id
    summary["plan"] = plan.name
    summary["max_video_seconds"] = plan.max_video_seconds
    summary["effective_max_duration_s"] = outcome.effective_max_duration_s
    summary["longform"] = True
    verify_path = directory / "verify.json"
    verify_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def _with_dialogue_script(providers: Providers, payload: dict) -> Providers:
    """A multi-speaker dialogue or news script replaces the script provider and bypasses the director."""
    from dataclasses import replace

    from video_studio.dialogue import DialogueScriptProvider

    return replace(providers, script=DialogueScriptProvider(payload), director=None)


def _speaker_tts_factory(settings: Settings, tenant_id: uuid.UUID):
    """Per-speaker TTS provider factory supporting Kokoro, eSpeak, Fish Audio, Deepgram, and tenant Voicebox."""
    from video_studio.pipeline import ESPEAK_BASE_WPM, _deepgram, _fish_audio, _kokoro
    from video_studio.providers.offline import EspeakTTS
    from video_studio.voicebox import PREFIX, tts_for_job

    def make(voice: str, speed: float):
        if voice.startswith(PREFIX):
            return tts_for_job(settings, tenant_id, voice, speed)
        if settings.tts_provider == "kokoro":
            return _kokoro(settings, voice, speed)
        if settings.tts_provider == "fish_audio":
            return _fish_audio(settings, None if voice == "fish-default" else voice, speed, tenant_id=tenant_id)
        if settings.tts_provider == "deepgram":
            return _deepgram(settings, speed)
        return EspeakTTS(voice=voice, words_per_minute=round(ESPEAK_BASE_WPM * speed))

    return make


def _caption_choice(job: Job, settings: Settings):
    """The job's caption options, with the tenant's font file resolved (fetched from S3 when stored there).

    A font deleted or missing since the job was created leaves captions in the default font."""
    from video_studio.pipeline import CaptionChoice

    opts = job.options or {}
    if not any(k in opts for k in ("caption_style", "caption_font", "caption_emoji")):
        return None
    choice = CaptionChoice(style=opts.get("caption_style"), emoji=opts.get("caption_emoji"))
    font_id = opts.get("caption_font")
    if not font_id:
        return choice
    from dataclasses import replace

    from video_studio.db import CaptionFont
    from video_studio.fonts import font_key, font_path

    with session_scope() as db:
        font = db.get(CaptionFont, uuid.UUID(font_id))
        if font is None or font.tenant_id != job.tenant_id:
            log.warning("job %s: caption font %s no longer exists; using the default font", job.id, font_id)
            return choice
        name, fmt, sha = font.name, font.format, font.sha256
    path = font_path(settings.data_dir, job.tenant_id, uuid.UUID(font_id), fmt)
    if not path.exists() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        from_settings(settings).get_file(font_key(job.tenant_id, uuid.UUID(font_id)), path)
    return replace(choice, font_id=font_id, font_name=name, font_file=path, font_sha256=sha)


def _library_media_options(job: Job) -> dict | None:
    """Tenant media library options stored on a topic job, or None when none were requested."""
    opts = job.options or {}
    keys = ("scene_media_ids", "music_media_id", "music_gain_db", "music_duck", "logo_media_id", "logo_corner")
    picked = {k: opts[k] for k in keys if k in opts and opts[k] is not None}
    return picked or None


def _record_visuals(summary: dict, job: Job, settings: Settings, directory: Path | None = None) -> None:
    """The job's visuals choice (asked for and actually used) in its result, derived from media.json provenance."""
    from video_studio.pipeline import resolve_visuals, summarize_visuals_provenance
    from video_studio.visual_styles import resolve_quality_tier

    opts = job.options or {}
    choice = resolve_visuals(settings, opts.get("visuals"))
    prov, warning = summarize_visuals_provenance(directory, choice)
    if opts.get("visual_style") is not None:
        prov["visual_style"] = opts["visual_style"]
    if opts.get("quality_tier") is not None:
        prov["quality_tier"] = opts["quality_tier"]
        if prov.get("used") in {"ai", "hybrid"} and settings.fal_api_key:
            tier_spec = resolve_quality_tier(settings, opts["quality_tier"])
            prov["fal_image_model"] = tier_spec.image_model
            prov["fal_video_model"] = tier_spec.video_model
    summary["visuals"] = prov
    if warning:
        existing_warnings = list(summary.get("warnings", []))
        if warning not in existing_warnings:
            summary["warnings"] = [*existing_warnings, warning]
        log.warning("job %s: %s", job.id, warning)


def _render_optional_exports(job: Job, directory: Path, summary: dict, settings: Settings) -> None:
    """Produce optional GIF preview and/or green-screen captions MP4 when requested on an export job."""
    import json

    opts = job.options or {}
    want_gif = bool(opts.get("include_gif"))
    want_gs = bool(opts.get("include_greenscreen_captions"))
    if not want_gif and not want_gs:
        return

    from video_studio.db import Tenant
    from video_studio.export_formats import (
        ExportFormatError,
        ExportOptions,
        ExportPlanRestrictionError,
        render_gif_export,
        render_greenscreen_captions_mp4,
    )
    from video_studio.timeline import Timeline
    from video_studio.usage import plan_for

    with session_scope() as db:
        tenant = db.get(Tenant, job.tenant_id)
        plan = plan_for(tenant)

    exports_meta: dict[str, dict] = {}
    try:
        if want_gif:
            rep = render_gif_export(
                directory / "output.mp4",
                directory / "preview.gif",
                width=int(opts.get("gif_width", 540)),
                fps=int(opts.get("gif_fps", 15)),
                max_duration_ms=int(opts.get("gif_max_duration_ms", 15_000)),
                timeout_s=min(settings.render_timeout_s, 180),
            )
            exports_meta["preview.gif"] = {
                "width": rep.width,
                "height": rep.height,
                "video_codec": rep.video_codec,
                "r_frame_rate": rep.r_frame_rate,
                "nb_frames": rep.nb_frames,
                "duration_ms": rep.duration_ms,
                "size_bytes": rep.size_bytes,
            }
        if want_gs:
            tl = Timeline.model_validate_json((directory / "timeline.json").read_text())
            audio_path: Path | None = None
            if tl.audio():
                cand = directory / tl.asset(tl.audio()[0].asset_id).path
                if cand.is_file():
                    audio_path = cand
            export_opts = ExportOptions(
                preset=opts.get("export_preset", "vertical"),
                fps=int(opts.get("export_fps", tl.fps)),
                resolution=opts.get("export_resolution", "1080p"),
                include_gif=want_gif,
                include_greenscreen_captions=True,
                chroma_hex=str(opts.get("chroma_hex", "#00FF00")),
                gif_width=int(opts.get("gif_width", 540)),
                gif_fps=int(opts.get("gif_fps", 15)),
                gif_max_duration_ms=int(opts.get("gif_max_duration_ms", 15_000)),
            )
            gs_timeout = min(settings.render_timeout_s, 600 if export_opts.resolution != "1080p" else 240)
            rep = render_greenscreen_captions_mp4(
                tl.captions(),
                directory / "captions_greenscreen.mp4",
                duration_ms=tl.duration_ms,
                options=export_opts,
                plan=plan,
                audio_path=audio_path,
                timeout_s=gs_timeout,
            )
            exports_meta["captions_greenscreen.mp4"] = {
                "width": rep.width,
                "height": rep.height,
                "video_codec": rep.video_codec,
                "audio_codec": rep.audio_codec,
                "r_frame_rate": rep.r_frame_rate,
                "nb_frames": rep.nb_frames,
                "duration_ms": rep.duration_ms,
                "size_bytes": rep.size_bytes,
                "chroma_hex": export_opts.chroma_hex,
            }
    except (ExportFormatError, ExportPlanRestrictionError, ValueError) as exc:
        raise RenderError(str(exc)) from exc

    summary["exports"] = exports_meta
    verify_path = directory / "verify.json"
    if verify_path.exists():
        verify_path.write_text(json.dumps(summary, indent=2, default=str))


def execute(job_id: uuid.UUID, settings: Settings, providers: Providers | None, final_attempt: bool) -> JobStatus:
    """Keep logging and telemetry context bound by one job from leaking into its caller or the next job."""
    from video_studio.telemetry import job_isolation_scope

    with job_isolation_scope():
        return copy_context().run(_execute, job_id, settings, providers, final_attempt)


def _probe_budget(reservation: Reservation, settings: Settings) -> ReconcileOutcome:
    """Read provider state only. Never create paid work during restart reconciliation."""
    if not reservation.provider_request_id:
        return ReconcileOutcome(status="unknown", note="missing provider request id; operator reconciliation required")
    if reservation.provider == "replicate" and settings.replicate_api_token:
        from video_studio.pipeline import _replicate_client

        with _replicate_client(settings) as client:
            return client.probe_prediction(reservation.provider_request_id, price_usd=reservation.reserved_usd)
    if reservation.provider == "fal" and settings.fal_api_key:
        from video_studio.providers.fal import FalClient

        meta = reservation.provider_meta or {}
        if meta.get("status_url") and meta.get("response_url"):
            try:
                with FalClient(settings.fal_api_key) as client:
                    result = client.run(
                        reservation.model or "",
                        {},
                        resume=(reservation.provider_request_id, meta["status_url"], meta["response_url"]),
                    )
                return ReconcileOutcome(
                    status="succeeded", actual_usd=reservation.reserved_usd, provider_meta={"result": result}
                )
            except ProviderError:
                return ReconcileOutcome(
                    status="unknown", note="fal outcome unconfirmed; operator reconciliation required"
                )
    if reservation.provider == "openrouter" and settings.openrouter_api_key:
        import httpx

        try:
            with httpx.Client(timeout=15) as client:
                response = client.get(
                    "https://openrouter.ai/api/v1/generation",
                    params={"id": reservation.provider_request_id},
                    headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
                )
                response.raise_for_status()
                cost = response.json()["data"]["total_cost"]
            if cost is not None:
                return ReconcileOutcome(
                    status="succeeded", actual_usd=float(cost), note="OpenRouter generation cost recovered"
                )
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
    return ReconcileOutcome(status="unknown", note="provider outcome unconfirmed; operator reconciliation required")


def _run_avatar_render_job(job: Job, settings: Settings, directory: Path, on_progress) -> dict:
    """Render a talking AI avatar presenter scene queued with kind='avatar_render' (VS-10-004)."""
    import shutil

    from video_studio import avatars as av
    from video_studio.db import AvatarScene

    opts = job.options or {}
    raw_sid = opts.get("avatar_scene_id")
    if not raw_sid:
        raise ValueError("avatar_render job missing avatar_scene_id")
    scene_id = uuid.UUID(str(raw_sid))
    approve_ext = bool(opts.get("approve_external_provider", False))
    on_progress(0.1, "rendering avatar scene")
    with session_scope() as db:
        scene = db.execute(
            select(AvatarScene).where(AvatarScene.id == scene_id, AvatarScene.tenant_id == job.tenant_id)
        ).scalar_one_or_none()
        if scene is None:
            raise LookupError("avatar scene not found")
        res = av.render_avatar_scene_files(
            scene=scene,
            settings=settings,
            db=db,
            approve_external_provider=approve_ext,
        )
        scene.status = "rendered"
        scene.output_path = res["output_path"]
        scene.output_sha256 = res["output_sha256"]
        scene.duration_ms = res["duration_ms"]
        scene.disclosure = res["disclosure"]
        scene.provenance = res["provenance"]
        scene.error = None
        scene.updated_at = utcnow()

    src_dir = av.scene_render_dir(settings.data_dir, job.tenant_id, scene_id)
    directory.mkdir(parents=True, exist_ok=True)
    for name in av.ALLOWED_ARTIFACT_NAMES:
        src = src_dir / name
        if src.is_file():
            shutil.copy2(src, directory / name)
    on_progress(1.0, "avatar rendered")
    return {
        "scene_type": "avatar",
        "avatar_scene_id": str(scene_id),
        "duration_ms": res["duration_ms"],
        "output_sha256": res["output_sha256"],
        "disclosure": res["disclosure"],
        "provenance": res["provenance"],
        "probe": res["probe"],
    }


def _execute(job_id: uuid.UUID, settings: Settings, providers: Providers | None, final_attempt: bool) -> JobStatus:
    job = claim(job_id)
    if job is None:
        with session_scope() as db:
            current = db.scalar(select(Job.status).where(Job.id == job_id))
        return current or JobStatus.FAILED
    from video_studio.observability import bind

    bind(job_id=str(job.id), tenant_id=str(job.tenant_id))
    from video_studio.telemetry import set_job_context

    set_job_context(str(job.id), str(job.tenant_id))
    log.info("job started", extra={"attempt": job.attempts})
    from video_studio.templates import Look, get_template

    if job.kind == "owned_composition":
        from sqlalchemy.orm import sessionmaker

        from video_studio.db import get_engine
        from video_studio.studio.owned_composition import CompositionError, CompositionRetry, OwnedCompositions

        service = OwnedCompositions(sessionmaker(get_engine()), settings.data_dir)
        try:
            with _Heartbeat(job.id, job.attempts):
                service.run_claimed(job.tenant_id, job.id, job.attempts, job.options, final_attempt=final_attempt)
        except CompositionRetry as exc:
            raise RetryableJobError(str(exc)) from exc
        except CompositionError:
            with session_scope() as db:
                return db.scalar(select(Job.status).where(Job.id == job.id)) or JobStatus.FAILED
        return JobStatus.SUCCEEDED
    if job.kind == "studio_publish":
        from video_studio.descript_publish_worker import run_claimed

        with _Heartbeat(job.id, job.attempts):
            return run_claimed(job, settings, final_attempt)
    if job.kind == "studio_import" and (job.options or {}).get("_composition"):
        from video_studio.studio.comp_import import run_claimed

        with _Heartbeat(job.id, job.attempts):
            return run_claimed(job, settings, final_attempt)
    if job.kind == "studio_agent_edit" and (job.options or {}).get("_title_card"):
        from video_studio.studio.title_card import run_claimed

        with _Heartbeat(job.id, job.attempts):
            return run_claimed(job, settings, final_attempt)
    from video_studio.studio.import_reservation import RESERVATION

    reserved_import = job.kind == "studio_import" and (job.options or {}).get(RESERVATION)
    named_render = job.kind == "studio_render" and (job.options or {}).get("named_composition_id")
    if job.kind in {"studio_agent_edit", CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND} or reserved_import or named_render:
        with _Heartbeat(job.id, job.attempts):
            return _run_scoped_studio_job(job, settings, final_attempt)
    if job.kind == "studio_drive_import":
        from video_studio.studio.drive_import import run_claimed

        with _Heartbeat(job.id, job.attempts):
            return run_claimed(job, settings, final_attempt)

    directory = None
    last = {"t": 0.0, "p": -1.0}

    def on_progress(fraction: float, detail: str) -> None:
        # Throttle DB writes: at most ~2/s unless the bar moved by 2 points.
        now = time.monotonic()
        if fraction < 1.0 and now - last["t"] < 0.5 and fraction - last["p"] < 0.02:
            return
        last.update(t=now, p=fraction)
        _set(job_id, progress=fraction, detail=detail[:160])

    try:
        with _Heartbeat(job_id):
            from video_studio import reference_service, style_from_url_service

            if job.kind == reference_service.KIND:
                return _run_reference_job(job, settings, on_progress)
            if job.kind == style_from_url_service.KIND:
                return _run_style_from_url_job(job, settings, on_progress)
            directory = job_dir(settings.data_dir, job.tenant_id, job.id)
            dub = job.kind == "dub"
            magic_clip = job.kind == MAGIC_CLIP_KIND
            transcript_cut = job.kind == "transcript_cut"
            broll_compose = job.kind == "broll_compose"
            music_video = job.kind == "music_video"
            longform = job.kind == LONGFORM_JOB_KIND
            avatar_render = job.kind == "avatar_render"
            uploaded = (
                (not dub)
                and (not magic_clip)
                and (not transcript_cut)
                and (not broll_compose)
                and (not music_video)
                and (not longform)
                and (not avatar_render)
                and job.source_upload_id is not None
            )
            studio = job.kind not in (
                "video",
                "dub",
                MAGIC_CLIP_KIND,
                "transcript_cut",
                "broll_compose",
                "music_video",
                LONGFORM_JOB_KIND,
                "avatar_render",
            )
            sourced = (
                (not dub)
                and (not magic_clip)
                and (not transcript_cut)
                and (not broll_compose)
                and (not music_video)
                and (not longform)
                and (not avatar_render)
                and (not studio)
                and (not uploaded)
                and bool((job.options or {}).get("source"))
            )
            voiceover = None
            speaker_tts_factory = None
            if (
                not uploaded
                and not studio
                and not dub
                and not magic_clip
                and not transcript_cut
                and not broll_compose
                and not music_video
                and not longform
                and not avatar_render
                and not sourced
            ):
                opts = job.options or {}
                custom_tpl_raw = opts.get("_custom_template")
                if isinstance(custom_tpl_raw, dict):
                    from video_studio.templates import Template

                    template = Template.model_validate(custom_tpl_raw)
                else:
                    from video_studio.templates import TEMPLATES

                    if job.template in TEMPLATES:
                        template = get_template(job.template)
                    else:
                        from video_studio.custom_presets import store_for_settings

                        template = (
                            store_for_settings(settings).get_catalog_template(str(job.tenant_id), job.template).template
                        )
                look = Look(
                    transition=opts.get("transition", "auto"),
                    effects=opts.get("effects", True),
                    music=opts.get("music"),
                )
                providers = providers or _job_providers(settings, template, job.tenant_id, opts, job_id=job.id)
                if opts.get("dialogue"):
                    providers = _with_dialogue_script(providers, opts["dialogue"])
                    speaker_tts_factory = _speaker_tts_factory(settings, job.tenant_id)
                elif opts.get("script"):
                    providers = _with_custom_script(providers, job.options["script"], longform=template.allows_longform)
            captions = (
                None
                if uploaded
                or studio
                or dub
                or magic_clip
                or transcript_cut
                or broll_compose
                or music_video
                or longform
                or avatar_render
                or sourced
                else _caption_choice(job, settings)
            )
            library_media = (
                None
                if uploaded
                or studio
                or dub
                or magic_clip
                or transcript_cut
                or broll_compose
                or music_video
                or longform
                or avatar_render
                or sourced
                else _library_media_options(job)
            )
            bk_meta = (job.options or {}).get("brand_kit") or {}
            brand_kit_id = (
                bk_meta.get("id")
                if not uploaded
                and not studio
                and not dub
                and not magic_clip
                and not transcript_cut
                and not broll_compose
                and not music_video
                and not longform
                and not avatar_render
                and not sourced
                and bk_meta.get("source") == "brand_kit_store"
                else None
            )
            char_meta = (job.options or {}).get("character") or {}
            character_id = (
                char_meta.get("id")
                if not uploaded
                and not studio
                and not dub
                and not magic_clip
                and not transcript_cut
                and not broll_compose
                and not music_video
                and not sourced
                and char_meta.get("id")
                else None
            )
            character_identity_hash = char_meta.get("identity_hash") if character_id is not None else None
            if (
                not uploaded
                and not studio
                and not dub
                and not magic_clip
                and not transcript_cut
                and not broll_compose
                and not music_video
                and not longform
                and not avatar_render
                and not sourced
            ):
                voiceover = _voiceover(job, settings)
            if dub:
                summary = _run_dub_job(job, settings, directory, on_progress)
            elif magic_clip:
                summary = _run_magic_clip_job(job, settings, directory, on_progress)
            elif transcript_cut:
                summary = _run_transcript_cut_job(job, settings, directory, on_progress)
            elif broll_compose:
                summary = _run_broll_compose_job(job, settings, directory, on_progress)
            elif music_video:
                summary = _run_music_video_job(job, settings, directory, on_progress)
            elif longform:
                summary = _run_longform_job(job, settings, directory, on_progress, providers=providers)
            elif avatar_render:
                summary = _run_avatar_render_job(job, settings, directory, on_progress)
            elif studio:
                summary = _run_studio_job(job, settings, directory, on_progress)
            elif uploaded:
                summary = _run_upload_job(job, settings, directory, on_progress)
            elif sourced:
                summary = _run_source_job(job, settings, directory, on_progress)
            else:
                from video_studio.providers.budget import reconcile_job_entries
                from video_studio.style_bible import load_active_bible, load_channel_bible

                reconcile_job_entries(
                    job.tenant_id,
                    job.id,
                    lambda res: _probe_budget(res, settings),
                    stale_after_s=settings.provider_reservation_stale_seconds,
                )
                active_bible = (job.options or {}).get("style_bible")
                if active_bible is None:
                    with session_scope() as db:
                        ch_meta = (job.options or {}).get("channel") or {}
                        active_bible = load_channel_bible(
                            db,
                            job.tenant_id,
                            job.channel_profile_id,
                            version=ch_meta.get("version"),
                        ) or load_active_bible(db, job.tenant_id)
                eff_max_ms = _max_duration_ms(job.tenant_id)
                max_duration_s = getattr(template, "max_duration_s", None)
                if max_duration_s is not None:
                    eff_max_ms = min(eff_max_ms, max_duration_s * 1000)
                opts_map = job.options or {}
                researched_run = opts_map.get("researched_script_run")
                if isinstance(researched_run, dict):
                    import json as _rjson

                    directory.mkdir(parents=True, exist_ok=True)
                    if not (directory / "research.json").exists() and researched_run.get("fact_sheet"):
                        (directory / "research.json").write_text(
                            _rjson.dumps(researched_run["fact_sheet"], indent=2, sort_keys=True),
                            encoding="utf-8",
                        )
                    if not (directory / "verification.json").exists() and researched_run.get("verification"):
                        (directory / "verification.json").write_text(
                            _rjson.dumps(researched_run["verification"], indent=2, sort_keys=True),
                            encoding="utf-8",
                        )
                    if not (directory / "script.json").exists() and researched_run.get("script_payload"):
                        (directory / "script.json").write_text(
                            _rjson.dumps(researched_run["script_payload"], indent=2, sort_keys=True),
                            encoding="utf-8",
                        )
                extra_research_sources: list = []
                wanted_source_ids = opts_map.get("research_source_ids") or []
                if wanted_source_ids:
                    from video_studio.db import ResearchSource
                    from video_studio.research.sources import source_from_general_doc
                    from video_studio.research_api import _doc_from_row

                    with session_scope() as db:
                        rows = (
                            db.execute(
                                select(ResearchSource).where(
                                    ResearchSource.tenant_id == job.tenant_id,
                                    ResearchSource.source_id.in_(list(wanted_source_ids)),
                                )
                            )
                            .scalars()
                            .all()
                        )
                        for row in rows:
                            extra_research_sources.append(source_from_general_doc(_doc_from_row(row), job.topic))
                summary = run_pipeline(
                    job.topic,
                    directory,
                    providers,
                    settings,
                    on_stage=lambda s: _set(job_id, stage=s),
                    is_cancelled=lambda: _cancel_requested(job_id),
                    on_progress=on_progress,
                    template=template,
                    max_duration_ms=eff_max_ms,
                    look=look,
                    voiceover=voiceover,
                    style_bible=active_bible,
                    tenant_id=job.tenant_id,
                    job_id=job.id,
                    library_media=library_media,
                    brand_kit_id=brand_kit_id,
                    lower_thirds=tuple(opts_map.get("lower_thirds") or ()),
                    speaker_tts_factory=speaker_tts_factory,
                    character_id=character_id,
                    character_identity_hash=character_identity_hash,
                    research_outline=opts_map.get("research_outline"),
                    extra_research_sources=tuple(extra_research_sources),
                    research_domain=(
                        opts_map.get("research_domain")
                        or ("general" if opts_map.get("research_mode") == "researched" else None)
                    ),
                    research_rubric_threshold=opts_map.get("research_rubric_threshold"),
                    **({"captions": captions} if captions is not None else {}),
                )
            if (
                not uploaded
                and not studio
                and not dub
                and not magic_clip
                and not transcript_cut
                and not music_video
                and not longform
                and not sourced
            ):
                _render_optional_exports(job, directory, summary, settings)
                _record_visuals(summary, job, settings, directory)
            if (job.options or {}).get("caption_language"):
                summary["caption_language"] = job.options["caption_language"]
            if (job.options or {}).get("scene_edit"):
                summary["scene_edit"] = job.options["scene_edit"]
                import json as _json

                verify_path = directory / "verify.json"
                if verify_path.is_file():
                    verify_path.write_text(_json.dumps(summary, indent=2, sort_keys=True))
            if not studio and not dub and not magic_clip and not longform:
                from video_studio.metadata import write_bundle

                try:
                    summary["metadata"] = write_bundle(
                        directory, settings, preserve_captions=job.source_job_id is not None
                    )
                except Exception:  # the video is done; a missing title/cover must not fail the job
                    log.warning("job %s metadata bundle failed", job_id, exc_info=True)
                _write_scorecard(job, settings)
    except Cancelled:
        _set(job_id, status=JobStatus.CANCELLED, finished_at=utcnow())
        return JobStatus.CANCELLED
    except (ProviderError, RenderError, OSError) as exc:
        retryable = getattr(exc, "retryable", isinstance(exc, OSError))
        log.warning("job %s failed (retryable=%s): %s", job_id, retryable, exc)
        if retryable and not final_attempt:
            _set(job_id, status=JobStatus.QUEUED, error=str(exc)[:2000])
            raise RetryableJobError(str(exc)) from exc
        partial = _partial(directory) if directory is not None and directory.is_dir() else None
        _set(job_id, status=JobStatus.FAILED, error=str(exc)[:2000], finished_at=utcnow(), result=partial)
        return JobStatus.FAILED
    except Exception as exc:
        log.exception("job %s crashed", job_id)
        _set(job_id, status=JobStatus.FAILED, error=f"internal error: {type(exc).__name__}", finished_at=utcnow())
        return JobStatus.FAILED
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        try:
            store = from_settings(settings)
            for name in available_downloads(directory, only_existing=studio):
                store.put_file(object_key(job.tenant_id, job.id, name), directory / name, DOWNLOADABLE[name])
        except Exception as exc:
            log.warning("job %s upload failed: %s", job_id, exc)
            if not final_attempt:
                _set(job_id, status=JobStatus.QUEUED, error=f"upload failed: {type(exc).__name__}")
                raise RetryableJobError(str(exc)) from exc
            _set(job_id, status=JobStatus.FAILED, error="upload failed", finished_at=utcnow())
            return JobStatus.FAILED
    # Render intermediates are only needed while rendering; edits and exports reuse script, media and narration.
    shutil.rmtree(directory / "work", ignore_errors=True)
    _set(
        job_id,
        status=JobStatus.SUCCEEDED,
        result=summary,
        stage=None,
        progress=1.0,
        detail="done",
        finished_at=utcnow(),
    )
    log.info(
        "job succeeded", extra={"duration_ms": summary.get("duration_ms"), "size_bytes": summary.get("size_bytes")}
    )
    return JobStatus.SUCCEEDED
