"""Durable project identity for native media imports.

The reservation and queue record are committed together. Imports created before
reservations existed keep the original worker path.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus
from video_studio.ingest import clean_filename
from video_studio.render import RenderError

RESERVATION = "reserved_project_id"


def reserve(db: Session, tenant_id: UUID, options: dict) -> StudioProject:
    name = (
        options.get("name")
        or Path(
            clean_filename(options.get("filename") or urlsplit(options["url"]).path.rsplit("/", 1)[-1] or "media")
        ).stem
    )
    # Use the same naming rules as the native project API.
    from video_studio.studio_api import _unique_name

    project = StudioProject(
        tenant_id=tenant_id, name=_unique_name(db, tenant_id, name), folder=options.get("folder", "/")
    )
    db.add(project)
    db.flush()
    return project


def attach(db: Session, job: Job, upload_id: UUID) -> StudioProject:
    """A stale attempt, deleted project, or foreign asset cannot replace the winning source."""
    active = db.scalar(
        select(Job.id)
        .where(
            Job.id == job.id,
            Job.tenant_id == job.tenant_id,
            Job.attempts == job.attempts,
            Job.status == JobStatus.RUNNING,
        )
        .with_for_update()
    )
    if active is None:
        raise RenderError("the media import is no longer current")
    # Storage quota admission locks the workspace before the project.
    from video_studio.usage import lock_tenant

    lock_tenant(db, job.tenant_id)
    project = db.scalar(
        select(StudioProject)
        .where(
            StudioProject.id == UUID(job.options[RESERVATION]),
            StudioProject.tenant_id == job.tenant_id,
            StudioProject.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if project is None:
        raise RenderError("the media import is no longer current")
    upload = db.scalar(
        select(Upload).where(
            Upload.id == upload_id,
            Upload.tenant_id == job.tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    )
    if upload is None:
        raise RenderError("the imported source is unavailable")
    if project.upload_id is None:
        project.upload_id = upload.id
        project.duration_ms = upload.duration_ms
    return project


def attached_source(db: Session, job: Job) -> tuple[UUID, UUID, int, int] | None:
    """Recover a committed attachment when a worker restarts before writing its job result."""
    if RESERVATION not in (job.options or {}):
        return None
    row = db.execute(
        select(StudioProject.id, Upload.id, Upload.size_bytes, Upload.duration_ms)
        .join(Upload, Upload.id == StudioProject.upload_id)
        .where(
            StudioProject.id == UUID(job.options[RESERVATION]),
            StudioProject.tenant_id == job.tenant_id,
            StudioProject.deleted_at.is_(None),
            Upload.tenant_id == job.tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3] or 0


def publish_verified(job: Job, settings, name: str, path: Path, media, sha: str, size: int):
    """Publish one verified private file and its attachment together; other attempts never expose an upload."""
    from uuid import uuid4

    from sqlalchemy import func

    from video_studio.db import Tenant, session_scope, utcnow
    from video_studio.ingest import delete_upload_files, source_path
    from video_studio.quotas import check_upload_storage
    from video_studio.upload_api import HOLDING
    from video_studio.usage import plan_for

    candidate_id = uuid4()
    dest = source_path(settings.data_dir, job.tenant_id, candidate_id)
    wrote_storage = False
    try:
        with session_scope() as db:
            upload = Upload(
                id=candidate_id,
                tenant_id=job.tenant_id,
                filename=name,
                content_type="audio/flac" if media.container == "flac" else None,
                size_bytes=size,
                received_bytes=size,
                status=UploadStatus.READY,
                completed_at=utcnow(),
                sha256=sha,
                container=media.container,
                duration_ms=media.duration_ms,
                has_audio=True,
                width=getattr(media, "width", None),
                height=getattr(media, "height", None),
            )
            db.add(upload)
            project = attach(db, job, candidate_id)
            if project.upload_id != candidate_id:
                db.delete(upload)
            else:
                tenant = db.get_one(Tenant, job.tenant_id)
                held = db.scalar(
                    select(func.coalesce(func.sum(Upload.size_bytes), 0)).where(
                        Upload.tenant_id == job.tenant_id, Upload.status.in_(HOLDING), Upload.id != candidate_id
                    )
                )
                storage = check_upload_storage(plan_for(tenant), held, size)
                if not storage.allowed:
                    raise RenderError(storage.reason)
                wrote_storage = True
                dest.parent.mkdir(parents=True, exist_ok=True)
                path.replace(dest)
                if settings.storage_backend == "s3":
                    from video_studio.objectstore import from_settings, upload_key

                    from_settings(settings).put_file(
                        upload_key(job.tenant_id, candidate_id), dest, "application/octet-stream"
                    )
            db.flush()
            winner = attached_source(db, job)
            if winner is None:
                raise RenderError("the imported source is unavailable")
        return winner
    except Exception:
        if wrote_storage:
            # A lost COMMIT acknowledgement is ambiguous. A committed upload may already have other readers.
            with session_scope() as db:
                if db.get(Upload, candidate_id) is None:
                    delete_upload_files(settings, job.tenant_id, candidate_id)
        raise


def transcription_project(db: Session, job: Job, upload_id: UUID) -> StudioProject:
    """Lock the exact active attempt, project and verified upload before accepting its transcript or usage."""
    from video_studio.pipeline import Cancelled

    cancelled = db.scalar(
        select(Job.cancel_requested)
        .where(
            Job.id == job.id,
            Job.tenant_id == job.tenant_id,
            Job.attempts == job.attempts,
            Job.status == JobStatus.RUNNING,
        )
        .with_for_update()
    )
    if cancelled is None:
        raise RenderError("the media import is no longer current")
    if cancelled:
        raise Cancelled("transcribe")
    project = db.scalar(
        select(StudioProject)
        .join(Upload, Upload.id == StudioProject.upload_id)
        .where(
            StudioProject.id == UUID(job.options[RESERVATION]),
            StudioProject.tenant_id == job.tenant_id,
            StudioProject.deleted_at.is_(None),
            Upload.id == upload_id,
            Upload.tenant_id == job.tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if project is None:
        raise RenderError("the imported source is unavailable")
    return project
