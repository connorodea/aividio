"""Three-hour direct PUTs into the workspace library. Only a verified catalog item satisfies a reservation."""

import asyncio
import hashlib
import hmac
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from kombu.exceptions import OperationalError as BrokerUnavailable
from redis.exceptions import RedisError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.descript_drive_model import DriveImportItem
from video_studio.descript_http import DescriptRoute
from video_studio.direct_upload import LEASE, TTL, _base_url, stream_upload
from video_studio.ingest import UploadRejected
from video_studio.media_library import MediaLibraryQuotaError, MediaLibraryValidationError
from video_studio.observability import audit
from video_studio.studio.drive_import import KIND, WAIT, accept, existing, library, lock_job, manifest, record

router = APIRouter(route_class=DescriptRoute)
PATH = "/v1/studio/drive-media/uploads"


def deliver(job_id):
    from video_studio.worker import enqueue

    try:
        enqueue(job_id)
    except (BrokerUnavailable, RedisError, OSError):
        audit("studio.drive_import_dispatch_uncertain", job_id=str(job_id))


def signature(job, item):
    secret = get_settings().signing_secret
    if not secret:
        raise HTTPException(503, "Workspace uploads are unavailable.")
    parts = (
        "drive-media-put-v1",
        job.id,
        job.tenant_id,
        item.id,
        item.artifact_id,
        job.created_at.astimezone(UTC).isoformat(),
    )
    return "vs_put_" + hmac.digest(secret.encode(), "|".join(map(str, parts)).encode(), "sha256").hex()


def upload_link(job, item):
    return {
        "asset_id": item.id,
        "artifact_id": item.artifact_id,
        "upload_url": f"{_base_url()}{PATH}/{job.id}/{item.artifact_id}?signature={signature(job, item)}",
    }


def stage_path(tenant_id, item_id, lease):
    return get_settings().data_dir / "tenants" / str(tenant_id) / "drive-staging" / str(item_id) / str(lease)


def release_lease(job, item):
    if item.lease:
        shutil.rmtree(stage_path(job.tenant_id, item.id, item.lease), ignore_errors=True)
    item.lease = item.lease_until = None


def _expire(db, job):
    lib = library()
    for item in manifest(db, job.id):
        if item.artifact_id and item.state == "pending":
            release_lease(job, item)
            asset = existing(lib, job, item)
            if asset:
                record(db, job, item, asset)
            else:
                item.state, item.error = "error", "The upload URL expired before the file was received."
    # URL items and files already received remain eligible. The normal queue sweep delivers this job.
    job.stage, job.heartbeat_at = None, job.created_at


def expire_waiting(db, tenant=None):
    query = select(Job).where(
        Job.kind == KIND, Job.status == JobStatus.QUEUED, Job.stage == WAIT, Job.created_at <= utcnow() - TTL
    )
    if tenant is not None:
        query = query.where(Job.tenant_id == tenant)
    for job in db.scalars(query.with_for_update(skip_locked=True).limit(100)):
        _expire(db, job)


@dataclass(frozen=True)
class Transfer:
    job: UUID
    item: UUID
    tenant: UUID
    lease: UUID | None
    size: int
    deadline: datetime
    sha256: str | None

    def stage(self):
        return stage_path(self.tenant, self.item, self.lease)


def _begin(job_id, artifact_id, token, length):
    with session_scope() as db:
        job = lock_job(db, job_id)
        item = (
            db.scalar(
                select(DriveImportItem).where(
                    DriveImportItem.job_id == job_id, DriveImportItem.artifact_id == artifact_id
                )
            )
            if job
            else None
        )
        if item is None or not hmac.compare_digest(token.encode(), signature(job, item).encode()):
            raise HTTPException(404, "Upload not found.")
        now = utcnow()
        deadline = job.created_at + TTL
        if now >= deadline:
            if job.stage == WAIT and job.status == JobStatus.QUEUED:
                _expire(db, job)
                db.commit()
            raise HTTPException(403, "The upload URL has expired.")
        if job.cancel_requested or job.status in {JobStatus.CANCELLED, JobStatus.FAILED}:
            raise HTTPException(409, "The import is closed.")
        if length is not None and (
            not length.isascii() or not length.isdecimal() or len(length) > 20 or int(length) != item.expected_bytes
        ):
            raise HTTPException(400, "The request length differs from the declared file size.")
        if item.state != "success":
            if job.status != JobStatus.QUEUED or job.stage != WAIT or item.state != "pending":
                raise HTTPException(409, "The import is closed.")
            if item.lease_until and now < item.lease_until:
                raise HTTPException(409, "Another PUT is receiving this file.")
            release_lease(job, item)
            item.lease, item.lease_until = uuid4(), now + LEASE
            stage_path(job.tenant_id, item.id, item.lease).mkdir(parents=True, mode=0o700)
        return Transfer(job.id, item.id, job.tenant_id, item.lease, item.expected_bytes, deadline, item.sha256)


def _locked(db, transfer):
    job = lock_job(db, transfer.job)
    item = db.get(DriveImportItem, transfer.item)
    if (
        job is None
        or item is None
        or job.stage != WAIT
        or job.status != JobStatus.QUEUED
        or job.cancel_requested
        or job.tenant_id != transfer.tenant
        or item.job_id != job.id
        or not item.lease
        or item.lease != transfer.lease
        or not item.lease_until
        or utcnow() >= item.lease_until
    ):
        raise HTTPException(409, "This PUT is no longer current.")
    if utcnow() >= transfer.deadline:
        _expire(db, job)
        db.commit()
        raise HTTPException(403, "The upload URL has expired.")
    return job, item


def _pulse(transfer):
    with session_scope() as db:
        _, item = _locked(db, transfer)
        item.lease_until = utcnow() + LEASE


def _finish(transfer, path):
    with session_scope() as db:
        job, item = _locked(db, transfer)
        try:
            lib = library()
            # A previous process may have committed the library insertion immediately before losing its PG transaction.
            prior = existing(lib, job, item)
            if prior:
                with path.open("rb") as incoming:
                    if hashlib.file_digest(incoming, "sha256").hexdigest() != prior.sha256:
                        raise HTTPException(409, "A different file was already accepted.")
            accept(db, job, item, path, lib)
            # Remove the received bytes before releasing the durable lease. The library owns its verified copy.
            shutil.rmtree(transfer.stage())
        except (MediaLibraryValidationError, UploadRejected):
            raise HTTPException(400, "The uploaded media failed validation.") from None
        except MediaLibraryQuotaError:
            raise HTTPException(429, "The uploaded media exceeds a workspace plan limit.") from None
        db.flush()
        pending = db.scalar(
            select(DriveImportItem.id)
            .where(
                DriveImportItem.job_id == job.id,
                DriveImportItem.artifact_id.is_not(None),
                DriveImportItem.state == "pending",
            )
            .limit(1)
        )
        if pending is None:
            job.stage, job.heartbeat_at = None, utcnow()
    if pending is None:
        deliver(transfer.job)


def _release(transfer):
    with session_scope() as db:
        job = lock_job(db, transfer.job)
        item = db.get(DriveImportItem, transfer.item)
        if job and item and item.lease == transfer.lease:
            release_lease(job, item)
    shutil.rmtree(transfer.stage(), ignore_errors=True)


@router.put(PATH + "/{job_id}/{artifact_id}", status_code=204, response_class=Response, include_in_schema=False)
async def put_drive_artifact(job_id: UUID, artifact_id: UUID, request: Request):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
        raise HTTPException(400, "PUT the complete file as application/octet-stream.")
    transfer = await run_in_threadpool(
        _begin, job_id, artifact_id, request.query_params.get("signature", ""), request.headers.get("content-length")
    )
    try:
        async with asyncio.timeout(max(0, (transfer.deadline - utcnow()).total_seconds())):
            if transfer.sha256:
                if not hmac.compare_digest(await stream_upload(request, transfer.size), transfer.sha256):
                    raise HTTPException(409, "A different file was already accepted.")
            else:
                part = transfer.stage() / "part"
                with part.open("xb") as out:
                    await stream_upload(request, transfer.size, out, lambda: _pulse(transfer))
                await run_in_threadpool(_finish, transfer, part)
    except TimeoutError:
        raise HTTPException(403, "The upload URL has expired.") from None
    except FileNotFoundError:
        raise HTTPException(409, "This PUT is no longer current.") from None
    finally:
        if transfer.lease:
            await run_in_threadpool(_release, transfer)
    return Response(status_code=204)
