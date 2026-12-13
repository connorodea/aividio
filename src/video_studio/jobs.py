"""Job execution with explicit state transitions. Used by the Celery task and by tests."""

import logging
import shutil
import time
import uuid
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import and_, func, or_, select, update

from video_studio.config import Settings, get_settings
from video_studio.db import TERMINAL, Job, JobStatus, session_scope, utcnow
from video_studio.pipeline import Cancelled, Providers, run_pipeline
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError
from video_studio.storage import DOWNLOADABLE, available_downloads, job_dir
from video_studio.usage import CREATIVE_RENDER_KIND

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


def max_attempts() -> int:
    return get_settings().max_retries + 1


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
        log.error("job %s failed: worker lost on every attempt; not re-queued", job_id)
        audit("job.failed_worker_lost", job_id=str(job_id), attempts=attempts or max_attempts())


class JobDeferred(Exception):
    """The tenant is at its plan's concurrency limit; try again later without spending a retry."""


def claim(job_id: uuid.UUID) -> Job | None:
    """Move a queued (or interrupted running) job to RUNNING. Returns None if nothing to do."""
    try:
        return _claim(job_id)
    except JobDeferred:
        _set(job_id, heartbeat_at=utcnow())  # its broker message is alive: requeue_lost must leave it alone
        raise


def _claim(job_id: uuid.UUID) -> Job | None:
    cancelled_row = None
    capped_row = None
    with session_scope() as db:
        job = db.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one_or_none()
        if job is None or job.status in TERMINAL:
            return None
        # A requeued editing job must observe confirmation from its already-started native turn.
        if job.cancel_requested and job.agent_run_id is None:
            if job.kind == "owned_composition":
                from video_studio.studio.owned_composition import discard_unpublished as discard_cut

                discard_cut(db, job, get_settings().data_dir)
            if job.kind == "studio_import" and (job.options or {}).get("_composition"):
                from video_studio.studio.comp_import import discard_unpublished

                discard_unpublished(db, job, get_settings())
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
                job.status, job.finished_at = JobStatus.FAILED, utcnow()
                job.error = job.error or WORKER_LOST_ERROR
                job.detail = "attempt limit reached"
                attempts = job.attempts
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
                        raise JobDeferred(str(job_id))
                job.status = JobStatus.RUNNING
                job.heartbeat_at = utcnow()
                job.attempts += 1
                job.started_at = job.started_at or utcnow()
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
        stale = or_(Job.heartbeat_at < cutoff, and_(Job.heartbeat_at.is_(None), Job.started_at < cutoff))
        failed = db.execute(
            update(Job)
            .where(Job.status == JobStatus.RUNNING, stale, Job.attempts >= limit)
            .values(
                status=JobStatus.FAILED,
                error=WORKER_LOST_ERROR,
                detail="attempt limit reached",
                finished_at=utcnow(),
            )
            .returning(Job.id)
        ).all()
        if failed:
            for job in db.scalars(
                select(Job).where(Job.id.in_([r[0] for r in failed]), Job.kind == "owned_composition")
            ):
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


def _run_upload_job(job: Job, settings: Settings, directory, on_progress) -> dict:
    """Caption an uploaded video. The source is read from local storage, or fetched from S3 when missing."""
    from video_studio.asset_library import library_dir
    from video_studio.caption_pipeline import CaptionOptions, run_caption_pipeline
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import source_path

    with session_scope() as db:
        upload = db.get(Upload, job.source_upload_id)
        if upload is None or upload.tenant_id != job.tenant_id or upload.status != UploadStatus.READY:
            raise RenderError("the uploaded video is no longer available")
        container, sha = upload.container, upload.sha256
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
    )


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
            job.kind == CREATIVE_RENDER_KIND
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


def _job_providers(settings: Settings, template, tenant_id: uuid.UUID, opts: dict) -> Providers:
    """Providers for a topic job. A Voicebox voice narrates with the tenant's own server, never another voice."""
    from video_studio.pipeline import build_providers
    from video_studio.voicebox import PREFIX, tts_for_job

    voice, speed, visuals = opts.get("voice"), opts.get("speed"), opts.get("visuals")
    if not (isinstance(voice, str) and voice.startswith(PREFIX)):
        return build_providers(settings, template, voice=voice, speed=speed, visuals=visuals)
    from dataclasses import replace

    tts = tts_for_job(settings, tenant_id, voice, speed)
    providers = build_providers(settings, template, visuals=visuals)
    director = providers.director
    if director is not None:
        director = replace(director, tts=lambda _voice, _speed: tts, voice=None)
    return replace(providers, tts=tts, director=director)


def _with_custom_script(providers: Providers, text: str) -> Providers:
    """The user's script replaces the script provider. The director would rewrite it, so it does not run."""
    from dataclasses import replace

    from video_studio.script_text import CustomScriptProvider

    return replace(providers, script=CustomScriptProvider(text), director=None)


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


def _record_visuals(summary: dict, job: Job, settings: Settings) -> None:
    """The job's visuals choice (asked for and used) in its result, with a warning when "ai" fell back to stock."""
    from video_studio.pipeline import resolve_visuals

    choice = resolve_visuals(settings, (job.options or {}).get("visuals"))
    summary["visuals"] = choice.provenance()
    if choice.warning:
        summary["warnings"] = [*summary.get("warnings", []), choice.warning]
        log.warning("job %s: %s", job.id, choice.warning)


def execute(job_id: uuid.UUID, settings: Settings, providers: Providers | None, final_attempt: bool) -> JobStatus:
    """Keep logging and telemetry context bound by one job from leaking into its caller or the next job."""
    from video_studio.telemetry import job_isolation_scope

    with job_isolation_scope():
        return copy_context().run(_execute, job_id, settings, providers, final_attempt)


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
    if job.kind in {"studio_agent_edit", CREATIVE_RENDER_KIND} or reserved_import or named_render:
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
            directory = job_dir(settings.data_dir, job.tenant_id, job.id)
            uploaded = job.source_upload_id is not None
            studio = job.kind != "video"
            voiceover = None
            if not uploaded and not studio:
                template = get_template(job.template)
                opts = job.options or {}
                look = Look(transition=opts.get("transition", "auto"), effects=opts.get("effects", True))
                providers = providers or _job_providers(settings, template, job.tenant_id, opts)
                if opts.get("script"):
                    providers = _with_custom_script(providers, job.options["script"])
            captions = None if uploaded or studio else _caption_choice(job, settings)
            if captions is not None and providers is not None and providers.director is not None:
                # The director renders its own captions; a job that picks its caption look runs the one-shot pipeline.
                from dataclasses import replace

                providers = replace(providers, director=None)
            if not uploaded and not studio:
                voiceover = _voiceover(job, settings)
            if studio:
                summary = _run_studio_job(job, settings, directory, on_progress)
            elif uploaded:
                summary = _run_upload_job(job, settings, directory, on_progress)
            else:
                summary = run_pipeline(
                    job.topic,
                    directory,
                    providers,
                    settings,
                    on_stage=lambda s: _set(job_id, stage=s),
                    is_cancelled=lambda: _cancel_requested(job_id),
                    on_progress=on_progress,
                    template=template,
                    max_duration_ms=_max_duration_ms(job.tenant_id),
                    look=look,
                    voiceover=voiceover,
                    **({"captions": captions} if captions is not None else {}),
                )
            if not uploaded and not studio:
                _record_visuals(summary, job, settings)
            if (job.options or {}).get("caption_language"):
                summary["caption_language"] = job.options["caption_language"]
            if not studio:
                from video_studio.metadata import write_bundle

                try:
                    summary["metadata"] = write_bundle(directory, settings)
                except Exception:  # the video is done; a missing title/cover must not fail the job
                    log.warning("job %s metadata bundle failed", job_id, exc_info=True)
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
