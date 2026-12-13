"""Render an admitted cut and atomically expose its private revision after artifact storage succeeds."""

import logging
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from video_studio.config import Settings
from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.jobs import RetryableJobError, _attempt_inactive, _max_duration_ms, _set_attempt
from video_studio.pipeline import Cancelled
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError
from video_studio.storage import DOWNLOADABLE, available_downloads, job_dir
from video_studio.studio import jobs
from video_studio.studio import usage as meter

log = logging.getLogger(__name__)


def _failed_attempt(job: Job, retry: bool, error: str) -> JobStatus:
    final_row = None
    with session_scope() as db:
        current = db.scalar(select(Job).where(Job.id == job.id).with_for_update())
        if current is None:
            return JobStatus.FAILED
        if current.status != JobStatus.RUNNING or current.attempts != job.attempts:
            return current.status
        if current.cancel_requested:
            current.status, current.finished_at = JobStatus.CANCELLED, utcnow()
        elif retry:
            current.status, current.error = JobStatus.QUEUED, error
        else:
            current.status, current.error, current.finished_at = JobStatus.FAILED, error, utcnow()
        status = current.status
        final_row = (current.status, current.stage, current.progress, current.detail, current.error, current.result)
    if final_row is not None:
        from video_studio.jobs import _emit_update

        _emit_update(job.id, {"status": status}, final_row)
    if status == JobStatus.QUEUED:
        raise RetryableJobError(error)
    return status


def run_claimed(job: Job, settings: Settings, final_attempt: bool) -> JobStatus:
    root = job_dir(settings.data_dir, job.tenant_id, job.id)
    staging: Path | None = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="publish-", dir=root))
        ctx = jobs.Context(
            job,
            settings,
            staging,
            lambda stage: _set_attempt(job, stage=stage),
            lambda: _attempt_inactive(job),
            lambda progress, detail: _set_attempt(job, progress=progress, detail=detail[:160]),
            _max_duration_ms(job.tenant_id, settings),
        )
        summary = render(ctx)
        return finish(job, settings, root, staging, summary)
    except Cancelled:
        # The active claim's cancellation is handled under the same lock as retries and failures.
        return _failed_attempt(job, False, "Publication cancelled.")
    except (ProviderError, RenderError, OSError) as exc:
        retryable = getattr(exc, "retryable", isinstance(exc, OSError))
        return _failed_attempt(job, retryable and not final_attempt, str(exc)[:2000])
    except Exception:
        log.exception("publication failed for job %s", job.id)
        return _failed_attempt(job, not final_attempt, "Private publication could not be activated.")
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def render(ctx):
    project = jobs.load_project(ctx.job)
    snapshot = ctx.options["_publish_source"]
    if (str(project.upload_id or ""), str(project.source_job_id or "")) != (snapshot["upload_id"], snapshot["job_id"]):
        raise RenderError("the composition source changed after publication was requested")
    project.name, project.edl, project.transcript = snapshot["title"], snapshot["edl"], snapshot["transcript"]
    project.duration_ms = snapshot["duration_ms"]
    source = jobs.locate(ctx.settings, project)
    if jobs._sha256(source.path) != snapshot["sha256"]:
        raise RenderError("the source does not match its verified digest")
    if ctx.options["media_type"] == "Audio":
        if not source.has_audio:
            raise RenderError("the composition has no audio track")
        source = replace(source, has_video=False, width=0, height=0)
    elif not source.has_video:
        raise RenderError("the composition has no video track")
    summary = jobs.run_render(ctx, project=project, source=source, export_source_dir=ctx.dir.parent)
    if jobs._sha256(source.path) != snapshot["sha256"]:
        raise RenderError("the source changed while rendering")
    return summary


def _promote(job: Job, settings: Settings, root: Path, staging: Path) -> None:
    for source in staging.iterdir():
        if source.is_file() and (source.name == "source" or source.name.startswith("source.")):
            source.replace(root / source.name)
    names = available_downloads(staging, only_existing=True)
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        store = from_settings(settings)
        for name in names:
            store.put_file(object_key(job.tenant_id, job.id, name), staging / name, DOWNLOADABLE[name])
    for name in names:
        (staging / name).replace(root / name)


def finish(claim: Job, settings: Settings, root: Path, staging: Path, summary: dict) -> JobStatus:
    from video_studio.descript_publish import SharingWithdrawn, pin_render
    from video_studio.studio_api import owned_project

    final_row = None
    with session_scope() as db:
        project = owned_project(db, claim.tenant_id, UUID(summary["project_id"]), lock=True)
        job = db.scalar(select(Job).where(Job.id == claim.id, Job.tenant_id == project.tenant_id).with_for_update())
        if job.status != JobStatus.RUNNING or job.attempts != claim.attempts:
            return job.status
        now = utcnow()
        if job.cancel_requested:
            job.status, job.finished_at = JobStatus.CANCELLED, now
            final_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
        else:
            _promote(job, settings, root, staging)
            job.result = {key: value for key, value in summary.items() if key != "usage"}
            job.status, job.finished_at, job.stage, job.progress, job.detail = (
                JobStatus.SUCCEEDED,
                now,
                None,
                1.0,
                "done",
            )
            try:
                pin_render(db, project, job, historical=True)
            except SharingWithdrawn:
                job.status, job.result, job.detail = JobStatus.CANCELLED, None, "Sharing withdrawn."
                final_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
            else:
                meter.record(db, project.tenant_id, summary["usage"], job.id, project.id)
                final_row = (job.status, job.stage, job.progress, job.detail, job.error, job.result)
    if final_row is not None:
        from video_studio.jobs import _emit_update

        _emit_update(claim.id, {"status": final_row[0]}, final_row)
    return final_row[0]
