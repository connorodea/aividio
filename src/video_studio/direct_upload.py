"""A three-hour PUT capability for one private import artifact, bound to its native upload and job."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from kombu.exceptions import OperationalError as BrokerUnavailable
from redis.exceptions import RedisError
from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from video_studio.config import LOOPBACK_HOSTS, get_settings
from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus, session_scope, utcnow
from video_studio.descript_http import DescriptRoute
from video_studio.ingest import UploadRejected, delete_upload_files, finalize, is_audio, source_path, upload_dir
from video_studio.observability import audit
from video_studio.studio.import_reservation import RESERVATION, reserve
from video_studio.usage import admit

router = APIRouter(route_class=DescriptRoute)
TTL = timedelta(hours=3)
LEASE = timedelta(minutes=2)
WAITING = "awaiting_upload"
RECEIVING = "receiving_upload"
WAIT_STAGES = (WAITING, RECEIVING)
PUT_PATH = "/v1/studio/import-uploads"
# The Studio proxy admits up to 520 MiB per request. The plan and media-specific caps can be lower.
MAX_DIRECT_BYTES = 512 * 1024 * 1024
# Supported Studio filename extensions, MIME assertions, and their verified ffprobe containers.
MEDIA_TYPES = {
    ".mp4": ({"video/mp4"}, "mov"),
    ".m4v": ({"video/mp4", "video/x-m4v"}, "mov"),
    ".mov": ({"video/quicktime"}, "mov"),
    ".webm": ({"video/webm"}, "matroska"),
    ".mkv": ({"video/x-matroska"}, "matroska"),
    ".mp3": ({"audio/mpeg", "audio/mp3"}, "mp3"),
    ".flac": ({"audio/flac", "audio/x-flac"}, "flac"),
    ".wav": ({"audio/wav", "audio/x-wav", "audio/wave"}, "wav"),
    ".m4a": ({"audio/mp4", "audio/x-m4a"}, "mov"),
}


def _signature(job: Job, artifact: UUID) -> str:
    secret = get_settings().signing_secret
    if not secret:
        raise HTTPException(503, "Direct uploads are not configured.")
    created = job.created_at.astimezone(UTC).isoformat()
    subject = f"studio-import-put-v1|{job.id}|{job.tenant_id}|{job.source_upload_id}|{artifact}|{created}"
    # The standard Studio token prefix also ensures application error tracing scrubs this capability.
    return "vs_put_" + hmac.digest(secret.encode(), subject.encode(), "sha256").hex()


def _base_url() -> str:
    base = get_settings().public_base_url
    try:
        parts = urlsplit(base)
        _ = parts.port
    except ValueError:
        raise HTTPException(503, "Direct uploads are not configured.") from None
    if (
        (parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS))
        or not parts.hostname
        or parts.path not in {"", "/"}
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise HTTPException(503, "Direct uploads are not configured.")
    return base


def reserve_direct_source(db, tenant, filename, size, content_type):
    from video_studio.upload_api import UploadCreate, reserve_upload

    if content_type not in MEDIA_TYPES.get(Path(filename).suffix.lower(), (set(), ""))[0]:
        raise HTTPException(400, "The declared content type does not match this media filename.")
    if not 0 < size <= MAX_DIRECT_BYTES:
        raise HTTPException(400, "Invalid direct upload size. A single PUT accepts up to 512 MiB.")

    try:
        return reserve_upload(
            UploadCreate(filename=filename, size_bytes=size, content_type=content_type),
            tenant,
            db,
        )
    except HTTPException as exc:
        if exc.status_code in {413, 415}:
            raise HTTPException(400, exc.detail) from None
        raise


def direct_receipt(
    db: Session, tenant: UUID, key: str | None, spec: dict, *, callback_url: str | None = None
) -> tuple[Job, dict]:
    """Reserve source, job and project atomically. Replays keep the original IDs and expiration."""
    from video_studio.descript_callbacks import attach_callback, check_callback_replay
    from video_studio.studio_api import clean_folder

    filename = spec["filename"]
    try:
        spec = {**spec, "folder": clean_folder(spec["folder"])}
    except ValueError:
        raise HTTPException(400, "Invalid project folder.") from None
    base = _base_url()
    now = utcnow()
    expire_waiting_uploads(db, tenant=tenant)
    decision = admit(db, tenant, now)
    job = db.scalar(select(Job).where(Job.tenant_id == tenant, Job.idempotency_key == key)) if key else None
    if job is not None:
        if (job.options or {}).get("_direct_request") != spec:
            raise HTTPException(409, "Idempotency key reused with a different request.")
        check_callback_replay(db, job.id, tenant, callback_url)
    else:
        if not decision.allowed:
            raise HTTPException(429, decision.reason, headers={"Retry-After": str(decision.retry_after_s or 60)})
        upload = reserve_direct_source(db, tenant, filename, spec["file_size"], spec["content_type"])
        project = reserve(db, tenant, {"filename": filename, "folder": spec["folder"], "name": spec["name"]})
        job = Job(
            id=uuid4(),
            tenant_id=tenant,
            kind="studio_import",
            topic="Media import",
            idempotency_key=key,
            source_upload_id=upload.id,
            stage=WAITING,
            created_at=now,
            options={
                RESERVATION: str(project.id),
                "_direct_artifact": str(uuid4()),
                "_direct_request": spec,
                "_transcribe_import": True,
                "language": spec["language"],
                "filename": filename,
            },
        )
        db.add(job)
        db.flush()
        attach_callback(db, job, callback_url)
    return job, signed_target(job, base)


def signed_target(job: Job, base: str | None = None) -> dict:
    artifact = UUID(job.options["_direct_artifact"])
    url = f"{base or _base_url()}{PUT_PATH}/{job.id}/{artifact}?signature={_signature(job, artifact)}"
    return {"asset_id": job.source_upload_id, "artifact_id": artifact, "upload_url": url}


def require_native_upload(db: Session, upload: Upload) -> None:
    from video_studio.ingest import mixed_import_holds_upload

    if upload.status == UploadStatus.PENDING and db.scalar(
        select(mixed_import_holds_upload(upload.tenant_id, upload.id))
    ):
        raise HTTPException(409, "This composition source is reserved by its import.")
    if db.scalar(
        select(Job.id)
        .where(
            Job.tenant_id == upload.tenant_id,
            Job.source_upload_id == upload.id,
            Job.options["_direct_artifact"].as_string().is_not(None),
        )
        .limit(1)
    ):
        raise HTTPException(409, "Use the signed PUT URL for this import.")


def release_pending(db: Session, job: Job) -> None:
    """A caller holding the job lock can release only its uncommitted direct source."""
    assets = [job.source_upload_id, *(UUID(value) for value in job.options.get("_composition_staged", []))]
    uploads = db.scalars(
        select(Upload)
        .where(Upload.id.in_(assets), Upload.tenant_id == job.tenant_id, Upload.status == UploadStatus.PENDING)
        .order_by(Upload.id)
        .with_for_update()
    )
    settings = get_settings()
    retry = False
    for upload in uploads:
        if job.options.get("_composition"):
            # Keep each original charged until its private local bytes are gone.
            try:
                shutil.rmtree(upload_dir(settings.data_dir, job.tenant_id, upload.id))
            except FileNotFoundError:
                if upload_dir(settings.data_dir, job.tenant_id, upload.id).exists():
                    retry = True
                    continue
            except OSError:
                retry = True
                continue
        else:
            delete_upload_files(settings, job.tenant_id, upload.id)
        upload.status, upload.deleted_at = UploadStatus.DELETED, utcnow()
    if retry:
        job.options = {**job.options, "_direct_cleanup_pending": utcnow().isoformat()}
    elif "_direct_cleanup_pending" in job.options:
        job.options = {k: v for k, v in job.options.items() if k != "_direct_cleanup_pending"}


def _expire(db: Session, job: Job) -> None:
    release_pending(db, job)
    job.status, job.error, job.finished_at = JobStatus.FAILED, "The direct upload expired.", utcnow()


def expire_waiting_uploads(db: Session, tenant: UUID | None = None) -> None:
    if tenant is None:
        from video_studio.studio.comp_import import discard_unpublished

        # A reaper can die after committing the terminal state but before its cleanup callback.
        # The original upload reservation survives that gap, even without a retry marker.
        outstanding = exists().where(
            Upload.id == Job.source_upload_id, Upload.tenant_id == Job.tenant_id, Upload.status == UploadStatus.PENDING
        )
        last_try = Job.options["_direct_cleanup_pending"].as_string()
        cleanup = (
            select(Job)
            .where(
                Job.kind == "studio_import",
                Job.status.in_((JobStatus.CANCELLED, JobStatus.FAILED)),
                Job.options["_composition_digest"].as_string().is_not(None),
                Job.options["_direct_artifact"].as_string().is_not(None),
                or_(last_try.is_not(None), outstanding),
            )
            .order_by(last_try.asc().nulls_first(), Job.id)
            .limit(25)
            .with_for_update(skip_locked=True)
        )
        for job in db.scalars(cleanup):
            discard_unpublished(db, job, get_settings())
    q = select(Job).where(
        Job.kind == "studio_import",
        Job.status == JobStatus.QUEUED,
        Job.stage.in_(WAIT_STAGES),
        Job.created_at <= utcnow() - TTL,
        Job.options["_direct_artifact"].as_string().is_not(None),
    )
    if tenant is not None:
        q = q.where(Job.tenant_id == tenant)
    for job in db.scalars(q.limit(100).with_for_update(skip_locked=True)):
        _expire(db, job)


@dataclass(frozen=True)
class Transfer:
    job_id: UUID
    asset_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    lease: str
    size: int
    filename: str
    max_duration: int
    deadline: datetime
    accepted_sha: str | None
    composition: bool

    def stage_dir(self) -> Path:
        return upload_dir(get_settings().data_dir, self.tenant_id, self.asset_id) / f"incoming-{self.lease}"


def _locked_job(db: Session, job_id: UUID) -> Job | None:
    return db.scalar(select(Job).where(Job.id == job_id, Job.kind == "studio_import").with_for_update())


def _begin(job_id: UUID, artifact: UUID, signature: str, length: str | None) -> Transfer:
    from video_studio.upload_api import _plan, max_seconds

    with session_scope() as db:
        job = _locked_job(db, job_id)
        if (
            job is None
            or (job.options or {}).get("_direct_artifact") != str(artifact)
            or not signature.isascii()
            or len(signature) != 71
            or not hmac.compare_digest(signature, _signature(job, artifact))
        ):
            raise HTTPException(403, "Invalid upload signature.")
        now = utcnow()
        deadline = job.created_at + TTL
        if now >= deadline:
            if job.status == JobStatus.QUEUED and job.stage in WAIT_STAGES:
                _expire(db, job)
                db.commit()
            raise HTTPException(403, "The upload URL has expired.")
        if job.cancel_requested or job.status == JobStatus.CANCELLED:
            raise HTTPException(409, "This import was cancelled.")
        if not db.scalar(
            select(StudioProject.id).where(
                StudioProject.id == UUID(job.options[RESERVATION]),
                StudioProject.tenant_id == job.tenant_id,
                StudioProject.deleted_at.is_(None),
            )
        ):
            raise HTTPException(409, "The import project is unavailable.")
        upload = db.scalar(select(Upload).where(Upload.id == job.source_upload_id, Upload.tenant_id == job.tenant_id))
        if upload is None or upload.deleted_at is not None:
            raise HTTPException(409, "The import source is unavailable.")
        if length is not None and length != str(upload.size_bytes):
            raise HTTPException(400, "Content-Length must match the declared file size.")
        sha = job.options.get("_direct_sha256")
        lease = str(uuid4())
        if sha is None:
            if job.status != JobStatus.QUEUED or job.stage not in WAIT_STAGES or upload.status != UploadStatus.PENDING:
                raise HTTPException(409, "This import is no longer waiting for a file.")
            if job.stage == RECEIVING and job.heartbeat_at and job.heartbeat_at > now - LEASE:
                raise HTTPException(409, "Another PUT is in progress.")
            parent = upload_dir(get_settings().data_dir, job.tenant_id, upload.id)
            # A process that died mid-transfer can leave one partial file for its prior lease.
            if old_lease := job.options.get("_direct_lease"):
                shutil.rmtree(parent / f"incoming-{UUID(old_lease)}", ignore_errors=True)
            (parent / f"incoming-{lease}").mkdir(parents=True)
            job.options = {**job.options, "_direct_lease": lease}
            job.stage, job.heartbeat_at = RECEIVING, now
        return Transfer(
            job.id,
            upload.id,
            job.tenant_id,
            artifact,
            lease,
            upload.size_bytes,
            upload.filename,
            max_seconds(_plan(db, job.tenant_id), upload.filename),
            deadline,
            sha,
            bool(job.options.get("_composition")),
        )


def _owns(job: Job | None, t: Transfer) -> bool:
    return bool(
        job
        and job.status == JobStatus.QUEUED
        and not job.cancel_requested
        and job.stage == RECEIVING
        and job.options.get("_direct_lease") == t.lease
    )


def _heartbeat(t: Transfer, *, abort: bool = False) -> None:
    with session_scope() as db:
        job = _locked_job(db, t.job_id)
        if _owns(job, t):
            if utcnow() >= t.deadline:
                _expire(db, job)
                db.commit()
                if not abort:
                    raise HTTPException(403, "The upload URL has expired.")
                return
            if abort:
                job.stage = WAITING
                job.options = {k: v for k, v in job.options.items() if k != "_direct_lease"}
            job.heartbeat_at = utcnow()
        elif not abort:
            raise HTTPException(409, "This PUT is no longer current.")


def _publish(t: Transfer, part: Path) -> None:
    settings = get_settings()
    verified = part.with_name("verified")
    _heartbeat(t)
    try:
        media, sha = finalize(
            part, verified, t.max_duration, audio=is_audio(t.filename), require_audio=not t.composition
        )
    except (FileNotFoundError, UploadRejected) as exc:
        _heartbeat(t)  # Cancellation or expiration can remove the temporary file during inspection.
        if isinstance(exc, FileNotFoundError):
            raise HTTPException(409, "Upload interrupted. Retry the PUT.") from None
        raise HTTPException(400, str(exc)) from None
    if media.container != MEDIA_TYPES[Path(t.filename).suffix.lower()][1]:
        raise HTTPException(400, "The verified container does not match the declared media type.")
    with session_scope() as db:
        job = _locked_job(db, t.job_id)
        if not _owns(job, t):
            raise HTTPException(409, "This PUT is no longer current.")
        if utcnow() >= t.deadline:
            _expire(db, job)
            db.commit()
            raise HTTPException(403, "The upload URL has expired.")
        project = db.scalar(
            select(StudioProject)
            .where(
                StudioProject.id == UUID(job.options[RESERVATION]),
                StudioProject.tenant_id == t.tenant_id,
                StudioProject.deleted_at.is_(None),
            )
            .with_for_update()
        )
        upload = db.scalar(
            select(Upload)
            .where(Upload.id == t.asset_id, Upload.tenant_id == t.tenant_id, Upload.status == UploadStatus.PENDING)
            .with_for_update()
        )
        if project is None or upload is None or project.upload_id is not None:
            raise HTTPException(409, "The import source cannot be attached.")
        dest = source_path(settings.data_dir, t.tenant_id, t.asset_id)
        if settings.storage_backend == "s3":
            from video_studio.objectstore import from_settings, upload_key

            try:
                from_settings(settings).put_file(
                    upload_key(t.tenant_id, t.asset_id), verified, "application/octet-stream"
                )
            except Exception:
                raise HTTPException(503, "Source storage is temporarily unavailable. Retry the PUT.") from None
        verified.replace(dest)
        # A mixed import publishes this source and its siblings in one worker transaction.
        if not t.composition:
            upload.status = UploadStatus.READY
        upload.completed_at, upload.sha256 = utcnow(), sha
        if media.container == "flac":
            upload.content_type = "audio/flac"
        upload.received_bytes, upload.duration_ms, upload.container = t.size, media.duration_ms, media.container
        upload.width, upload.height, upload.has_audio = (
            getattr(media, "width", None),
            getattr(media, "height", None),
            is_audio(t.filename) or bool(media.audio_codec),
        )
        if not t.composition:
            project.upload_id, project.duration_ms = upload.id, media.duration_ms
        job.options = {k: v for k, v in job.options.items() if k != "_direct_lease"} | {"_direct_sha256": sha}
        job.stage, job.heartbeat_at = None, utcnow()
    from video_studio.worker import enqueue

    audit("studio.direct_upload_received", job_id=str(t.job_id), artifact_id=str(t.artifact_id))
    try:
        enqueue(t.job_id)
    except (BrokerUnavailable, RedisError, OSError):
        audit("studio.import_dispatch_uncertain", job_id=str(t.job_id))


async def stream_upload(request: Request, expected_size: int, out=None, heartbeat=None) -> str:
    size = 0
    digest = hashlib.sha256() if out is None else None
    last = time.monotonic()
    chunks = aiter(request.stream())
    while True:
        try:
            data = await asyncio.wait_for(anext(chunks), timeout=LEASE.total_seconds() / 2)
        except StopAsyncIteration:
            break
        except TimeoutError:
            raise HTTPException(400, "Upload stalled. PUT the complete file again.") from None
        size += len(data)
        if size > expected_size:
            raise HTTPException(400, "The request exceeds the declared file size.")
        if digest is not None:
            digest.update(data)
        else:
            await run_in_threadpool(out.write, data)
            if heartbeat is not None and time.monotonic() - last >= LEASE.total_seconds() / 3:
                await run_in_threadpool(heartbeat)
                last = time.monotonic()
    if size != expected_size:
        raise HTTPException(400, "The request is shorter than the declared file size.")
    return digest.hexdigest() if digest is not None else ""


@router.put(PUT_PATH + "/{job_id}/{artifact_id}", status_code=204, response_class=Response, include_in_schema=False)
async def put_artifact(job_id: UUID, artifact_id: UUID, request: Request) -> Response:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
        raise HTTPException(400, "PUT the file as application/octet-stream.")
    t = await run_in_threadpool(
        _begin, job_id, artifact_id, request.query_params.get("signature", ""), request.headers.get("content-length")
    )
    try:
        async with asyncio.timeout(max(0, (t.deadline - utcnow()).total_seconds())):
            if t.accepted_sha is not None:
                if not hmac.compare_digest(await stream_upload(request, t.size), t.accepted_sha):
                    raise HTTPException(409, "A different file was already accepted.")
            else:
                part = t.stage_dir() / "part"
                with part.open("xb") as out:
                    await stream_upload(request, t.size, out, lambda: _heartbeat(t))
                await run_in_threadpool(_publish, t, part)
    except FileNotFoundError:
        await run_in_threadpool(_heartbeat, t)
        raise HTTPException(409, "Upload interrupted. Retry the PUT.") from None
    except TimeoutError:
        raise HTTPException(403, "The upload URL has expired.") from None
    finally:
        if t.accepted_sha is None:
            await run_in_threadpool(shutil.rmtree, t.stage_dir(), ignore_errors=True)
            await run_in_threadpool(_heartbeat, t, abort=True)
    return Response(status_code=204)
