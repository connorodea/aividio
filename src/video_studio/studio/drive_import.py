"""Import into the tenant's rights-attested media library; a stable item ID owns one source and one charge."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from sqlalchemy import select

from video_studio import ingest, objectstore
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioUsage, Tenant, session_scope, utcnow
from video_studio.descript_drive_model import DriveImportItem
from video_studio.media_library import (
    MEDIA_PLAN_LIMITS,
    MediaLibraryNotFoundError,
    MediaLibraryQuotaError,
    MediaLibraryValidationError,
    RightsAttestation,
    TenantMediaLibrary,
)
from video_studio.pipeline import Cancelled
from video_studio.render import RenderError
from video_studio.studio.import_source import SEALED_SOURCE, source_url

KIND = "studio_drive_import"
WAIT = "awaiting_drive_upload"
TYPES = {
    ".flac": ("music", "flac", {"audio/flac", "audio/x-flac"}),
    ".wav": ("music", "wav", {"audio/wav", "audio/x-wav", "audio/wave"}),
    ".mp3": ("music", "mp3", {"audio/mpeg", "audio/mp3"}),
    ".m4a": ("music", "mov", {"audio/mp4", "audio/x-m4a"}),
    ".mp4": ("clip", "mov", {"video/mp4"}),
    ".m4v": ("clip", "mov", {"video/mp4", "video/x-m4v"}),
    ".mov": ("clip", "mov", {"video/quicktime"}),
    ".mkv": ("clip", "matroska", {"video/x-matroska"}),
    ".webm": ("clip", "matroska", {"video/webm"}),
    ".png": ("image", "png", {"image/png"}),
    ".jpg": ("image", "jpeg", {"image/jpeg"}),
    ".jpeg": ("image", "jpeg", {"image/jpeg"}),
    ".webp": ("image", "webp", {"image/webp"}),
}


def library():
    settings = get_settings()
    store = objectstore.from_settings(settings) if settings.storage_backend == "s3" else None
    return TenantMediaLibrary(settings.data_dir, store)


def manifest(db, job_id):
    return db.scalars(
        select(DriveImportItem).where(DriveImportItem.job_id == job_id).order_by(DriveImportItem.reference)
    ).all()


def lock_job(db, job_id):
    return db.scalar(select(Job).where(Job.id == job_id, Job.kind == KIND).with_for_update())


def active_job(db, attempt):
    job = lock_job(db, attempt.id)
    if (
        job is None
        or job.tenant_id != attempt.tenant_id
        or job.status != JobStatus.RUNNING
        or job.attempts != attempt.attempts
        or job.cancel_requested
    ):
        raise Cancelled("drive import stopped")
    return job


def attestation(job):
    rights = job.options["rights"]
    return RightsAttestation(**{**rights, "attested_at": datetime.fromisoformat(rights["attested_at"])}).validate()


def existing(lib, job, item):
    try:
        asset = lib.get(job.tenant_id, item.id)
    except MediaLibraryNotFoundError:
        return None
    if (
        asset.attestation != attestation(job)
        or asset.filename != Path(item.reference).name
        or asset.category != item.category
    ):
        raise RenderError("The reserved library asset does not match its import.")
    return asset


def record(db, job, item, asset):
    """Catalog insertion precedes this transaction. Replay recovers the exact owned asset by its reserved ID."""
    item.state, item.duration_ms, item.sha256 = "success", asset.duration_ms, asset.sha256
    item.sealed_url = item.lease = item.lease_until = None
    if asset.duration_ms and db.get(StudioUsage, item.id) is None:
        db.add(
            StudioUsage(
                id=item.id,
                job_id=job.id,
                tenant_id=job.tenant_id,
                kind="media_minutes",
                unit="minute",
                quantity=asset.duration_ms / 60_000,
            )
        )


def accept(db, job, item, path, lib):
    asset = existing(lib, job, item)
    if asset is None:
        suffix = Path(item.reference).suffix.lower()
        category, expected, _ = TYPES[suffix]
        if category == "music":
            detected = ingest.AUDIO_FAMILY_DEMUXERS[ingest.sniff_audio(path)]
        elif category == "clip":
            detected = ingest.FAMILY_DEMUXERS[ingest.sniff(path)]
        else:
            detected = ingest.sniff_image(path)
        if detected != expected:
            raise MediaLibraryValidationError("The file does not match its name.")
        asset = lib.upload(
            tenant_id=job.tenant_id,
            media_id=item.id,
            filename=Path(item.reference).name,
            category=item.category,
            data=path,
            plan_name=db.get_one(Tenant, job.tenant_id).plan,
            attestation=attestation(job),
        )
    record(db, job, item, asset)
    return asset


def stop_pending(db, job):
    """Caller holds the job lock, including on native cancellation. Reconcile any interrupted catalog commit."""
    lib = library()
    for item in manifest(db, job.id):
        if item.state != "pending":
            continue
        if item.lease:
            from video_studio.studio.drive_put import release_lease

            release_lease(job, item)
        asset = existing(lib, job, item)
        if asset is not None:
            record(db, job, item, asset)
        else:
            item.state = "cancelled"
            item.sealed_url = item.lease = item.lease_until = None


def _one(attempt, item_id, lib, directory, final_attempt):
    from video_studio.studio.jobs import _get

    with session_scope() as db:
        job = active_job(db, attempt)
        item = db.get_one(DriveImportItem, item_id)
        if item.state != "pending":
            return
        asset = existing(lib, job, item)
        if asset is not None:
            record(db, job, item, asset)
            return
        if item.sealed_url is None:
            raise RenderError("An expected upload is missing.")
        url = source_url(job.tenant_id, {SEALED_SOURCE: item.sealed_url})
        cap = MEDIA_PLAN_LIMITS[db.get_one(Tenant, job.tenant_id).plan].max_bytes_for(item.category)
    target = directory / str(item_id)
    try:
        try:
            _get(url, target, cap)
        except httpx.TransportError:
            if not final_attempt:
                raise OSError("The media source is temporarily unreachable.") from None
            error = "The media file could not be downloaded."
        except (httpx.HTTPError, httpx.InvalidURL, RenderError, ValueError):
            error = "The media file could not be downloaded."
        else:
            with session_scope() as db:
                job = active_job(db, attempt)
                item = db.get_one(DriveImportItem, item_id)
                try:
                    accept(db, job, item, target, lib)
                    return
                except (MediaLibraryValidationError, ingest.UploadRejected):
                    error = "The media file failed validation."
                except MediaLibraryQuotaError:
                    error = "The media exceeds a workspace plan limit."
        with session_scope() as db:
            active_job(db, attempt)
            item = db.get_one(DriveImportItem, item_id)
            item.state, item.error, item.sealed_url = "error", error, None
    finally:
        target.unlink(missing_ok=True)


def _import_items(attempt, job_dir, final_attempt):
    with session_scope() as db:
        job = active_job(db, attempt)
        ids = [item.id for item in manifest(db, job.id)]
    lib = library()
    job_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=job_dir, prefix="drive-import-") as directory:
        for index, item_id in enumerate(ids):
            with session_scope() as db:
                job = active_job(db, attempt)
                job.stage, job.progress = "import", index / len(ids)
            _one(attempt, item_id, lib, Path(directory), final_attempt)


def run_claimed(attempt, settings, final_attempt):
    """The native worker claimed this attempt. Recheck it under the same lock used by cancel and file acceptance."""
    import sqlite3

    from video_studio.jobs import RetryableJobError
    from video_studio.storage import job_dir

    retry = False
    failure = None
    try:
        _import_items(attempt, job_dir(settings.data_dir, attempt.tenant_id, attempt.id), final_attempt)
    except Cancelled:
        pass
    except (OSError, sqlite3.OperationalError):
        retry = not final_attempt
        failure = "Workspace media storage or its source was temporarily unavailable."
    except Exception:
        # Library drivers and input parsers can include private details in exception messages.
        failure = "The workspace import could not finish."

    with session_scope() as db:
        job = lock_job(db, attempt.id)
        if job is None:
            return JobStatus.FAILED
        if job.status != JobStatus.RUNNING or job.attempts != attempt.attempts:
            return job.status
        if job.cancel_requested:
            stop_pending(db, job)
            job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
            return job.status
        if retry:
            job.status, job.error = JobStatus.QUEUED, failure
        else:
            items = manifest(db, job.id)
            for item in items:
                if item.state == "pending":
                    # Reconcile a file committed by the library before the final PG transaction was interrupted.
                    asset = existing(library(), job, item)
                    if asset:
                        record(db, job, item, asset)
                    else:
                        item.state, item.error, item.sealed_url = "error", failure or "The file was not imported.", None
            succeeded = [item for item in items if item.state == "success"]
            job.finished_at, job.stage = utcnow(), None
            if not succeeded:
                job.status, job.error = JobStatus.FAILED, failure or "No media files were imported."
            else:
                ms = sum(item.duration_ms or 0 for item in succeeded)
                job.result = {
                    "kind": KIND,
                    "media_ms": ms,
                    "charged": [{"kind": "media_minutes", "quantity": ms / 60_000, "unit": "minute"}] if ms else [],
                }
                job.status, job.progress, job.error = JobStatus.SUCCEEDED, 1.0, None
            return job.status
    raise RetryableJobError(failure)
