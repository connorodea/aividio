"""Authenticated HTTP API and worker execution for face-tracking 9:16 auto-reframe (VS-07-004).

Routes:
  GET  /v1/reframe/status                    detector & FFmpeg availability
  POST /v1/reframe                           queue an async face-tracking 9:16 auto-reframe job (202 JobOut)
  GET  /v1/reframe                           list this tenant's auto-reframe jobs, newest first
  GET  /v1/reframe/{job_id}                  inspect one auto-reframe job, telemetry, verify.json, and signed links
  GET  /v1/reframe/{job_id}/verify           read verify.json (mode, fallback_center_crop, ratios) for a succeeded job
  GET  /v1/reframe/{job_id}/files/{filename} download output.mp4 or verify.json for a succeeded tenant-owned job
"""

from __future__ import annotations

import json
import logging
import mimetypes
import shutil
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from video_studio import ingest
from video_studio.api import DbSession, JobOut, TenantId
from video_studio.auto_reframe import (
    AutoReframeError,
    DetectorChoice,
    ReframeDetectorUnavailableError,
    ReframeResourceNotFoundError,
    plan_to_dict,
    reframe_landscape_to_vertical,
    reframe_status,
    resolve_face_detector,
    resolve_tenant_reframe_job,
)
from video_studio.config import Settings, get_settings
from video_studio.db import TERMINAL, Job, JobStatus, Upload, UploadStatus, session_scope
from video_studio.observability import audit
from video_studio.render import RenderError
from video_studio.storage import SigningError, available_downloads, check_writable, job_dir, sign

if TYPE_CHECKING:
    from video_studio.studio.jobs import Context

log = logging.getLogger(__name__)
router = APIRouter()

AUTO_REFRAME_KIND = "auto_reframe"
ALLOWED_REFRAME_FILES = frozenset({"output.mp4", "verify.json"})


# ---------- schemas ----------


class ReframeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_upload_id: uuid.UUID | None = Field(
        default=None, description="Ready tenant-owned video upload UUID to reframe"
    )
    source_job_id: uuid.UUID | None = Field(
        default=None, description="Succeeded tenant-owned job UUID whose video output will be reframed"
    )
    detector: DetectorChoice = Field(
        default="auto",
        description="Face detector backend: auto (MediaPipe if installed, else builtin), mediapipe, builtin",
    )
    output_width: int = Field(default=1080, ge=360, le=2160)
    output_height: int = Field(default=1920, ge=640, le=3840)
    fps: int = Field(default=30, ge=15, le=60)
    sample_fps: float = Field(default=12.0, ge=1.0, le=30.0)
    min_face_ratio: float = Field(default=0.05, ge=0.0, le=1.0)
    min_hold_s: float = Field(default=0.6, ge=0.0, le=10.0)
    max_pan_px_per_sec: float = Field(default=3400.0, ge=100.0, le=10000.0)
    deadband_px: float = Field(default=24.0, ge=0.0, le=400.0)
    smoothing_alpha: float = Field(default=0.55, gt=0.0, le=1.0)

    @field_validator("output_width", "output_height")
    @classmethod
    def _must_be_even(cls, value: int) -> int:
        if value % 2 != 0:
            raise ValueError("output dimensions must be even integers")
        return value

    @model_validator(mode="after")
    def _exactly_one_source(self) -> ReframeRequest:
        if bool(self.source_upload_id) == bool(self.source_job_id):
            raise ValueError("supply exactly one of 'source_upload_id' or 'source_job_id'")
        return self


class ReframeJobOut(JobOut):
    reframe: dict[str, Any] | None = None
    verify: dict[str, Any] | None = None
    files: dict[str, str] | None = None


# ---------- helpers ----------


def _owned_reframe_job(db: DbSession, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    job = db.scalar(
        select(Job).where(
            Job.id == job_id,
            Job.tenant_id == tenant_id,
            Job.kind == AUTO_REFRAME_KIND,
            Job.purged_at.is_(None),
        )
    )
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reframe job not found")
    return job


def _read_verify_json(settings: Settings, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict[str, Any] | None:
    verify_path = job_dir(settings.data_dir, tenant_id, job_id) / "verify.json"
    if not verify_path.is_file() or verify_path.is_symlink():
        return None
    try:
        loaded = json.loads(verify_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _signed_files(job: Job, settings: Settings) -> dict[str, str] | None:
    if job.status != JobStatus.SUCCEEDED or job.purged_at is not None:
        return None
    names = [
        name
        for name in available_downloads(job_dir(settings.data_dir, job.tenant_id, job.id), only_existing=True)
        if name in ALLOWED_REFRAME_FILES
    ]
    if not names:
        return {}
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        store = from_settings(settings)
        return {
            name: store.presigned_get(object_key(job.tenant_id, job.id, name), settings.signed_url_ttl_s, name)
            for name in names
        }
    try:
        base = settings.public_base_url.rstrip("/")
        return {
            name: (
                f"{base}/v1/media/"
                f"{sign(settings.signing_secret, job.tenant_id, job.id, name, settings.signed_url_ttl_s)}"
            )
            for name in names
        }
    except SigningError:
        return None


def _reframe_job_out(job: Job, settings: Settings) -> ReframeJobOut:
    base = JobOut.model_validate(job, from_attributes=True).model_dump()
    reframe_meta = (job.result or {}).get("reframe") if isinstance(job.result, dict) else None
    verify_payload = _read_verify_json(settings, job.tenant_id, job.id) if job.status == JobStatus.SUCCEEDED else None
    return ReframeJobOut(
        **base,
        reframe=reframe_meta if isinstance(reframe_meta, dict) else None,
        verify=verify_payload,
        files=_signed_files(job, settings),
    )


def _locate_source_job_mp4(settings: Settings, tenant_id: uuid.UUID, source_job_id: uuid.UUID) -> Path | None:
    directory = job_dir(settings.data_dir, tenant_id, source_job_id)
    for name in ("output.mp4", "reframed.mp4"):
        candidate = directory / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def _resolve_worker_source(ctx: Context, scratch: Path) -> Path:
    opts = ctx.options
    tenant_id = ctx.job.tenant_id
    settings = ctx.settings
    tenants_root = settings.data_dir / "tenants"

    raw_upload_id = opts.get("source_upload_id")
    if raw_upload_id:
        uid = uuid.UUID(str(raw_upload_id))
        with session_scope() as db:
            try:
                resolve_tenant_reframe_job(
                    tenants_root,
                    tenant_id,
                    ctx.job.id,
                    f"jobs/{ctx.job.id}/output.mp4",
                    session=db,
                    upload_id=uid,
                )
            except ReframeResourceNotFoundError as exc:
                raise RenderError(str(exc)) from exc
            upload = db.get(Upload, uid)
            if upload is None or upload.tenant_id != tenant_id or upload.status != UploadStatus.READY:
                raise RenderError("source upload is no longer ready")
            orig_name = upload.filename

        src_path = ingest.source_path(settings.data_dir, tenant_id, uid)
        if not src_path.exists() and settings.storage_backend == "s3":
            from video_studio.objectstore import from_settings, upload_key

            from_settings(settings).get_file(upload_key(tenant_id, uid), src_path)
        if not src_path.is_file() or src_path.is_symlink():
            raise RenderError("source upload file is missing")
        suffix = Path(orig_name).suffix or ".mp4"
        if not src_path.suffix:
            alias = scratch / f"source{suffix}"
            shutil.copy2(src_path, alias)
            return alias
        return src_path

    raw_job_id = opts.get("source_job_id")
    if raw_job_id:
        src_jid = uuid.UUID(str(raw_job_id))
        with session_scope() as db:
            try:
                src_job, _ = resolve_tenant_reframe_job(
                    tenants_root,
                    tenant_id,
                    src_jid,
                    f"jobs/{src_jid}/output.mp4",
                    session=db,
                )
            except ReframeResourceNotFoundError as exc:
                raise RenderError("source job not found") from exc
            if src_job.purged_at is not None or src_job.status != JobStatus.SUCCEEDED:
                raise RenderError("source job is not succeeded")
        found = _locate_source_job_mp4(settings, tenant_id, src_jid)
        if found is None and settings.storage_backend == "s3":
            from video_studio.objectstore import from_settings, object_key

            dest = scratch / "source.mp4"
            from_settings(settings).get_file(object_key(tenant_id, src_jid, "output.mp4"), dest)
            if dest.is_file():
                found = dest
        if found is None:
            raise RenderError("source job video output is missing")
        return found

    raise RenderError("auto_reframe job is missing source_upload_id or source_job_id")


# ---------- worker entry point (called via video_studio.studio.jobs.RUNNERS["auto_reframe"]) ----------


def run_reframe_context(ctx: Context) -> dict[str, Any]:
    """Execute one claimed `auto_reframe` job through the shared `studio.jobs` runner registry."""
    opts = ctx.options
    out_dir = ctx.dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / "output.mp4"
    verify_json = out_dir / "verify.json"

    ctx.stage("prepare", 0.05, "resolving landscape source and detector")
    detector_choice: DetectorChoice = str(opts.get("detector") or "auto")  # type: ignore[assignment]
    try:
        detector = resolve_face_detector(detector_choice)
    except (ReframeDetectorUnavailableError, ValueError) as exc:
        raise RenderError(str(exc)) from exc

    work_dir = out_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="reframe-in-", dir=work_dir) as scratch_str:
            src_mp4 = _resolve_worker_source(ctx, Path(scratch_str))
            ctx.stage("reframe", 0.25, f"tracking active speaker with {detector.name}")
            report = reframe_landscape_to_vertical(
                src_mp4,
                out_mp4,
                output_width=int(opts.get("output_width", 1080)),
                output_height=int(opts.get("output_height", 1920)),
                fps=int(opts.get("fps", 30)),
                sample_fps=float(opts.get("sample_fps", 12.0)),
                detector=detector,
                verify_json_path=verify_json,
                min_face_ratio=float(opts.get("min_face_ratio", 0.05)),
                min_hold_s=float(opts.get("min_hold_s", 0.6)),
                max_pan_px_per_sec=float(opts.get("max_pan_px_per_sec", 3400.0)),
                deadband_px=float(opts.get("deadband_px", 24.0)),
                smoothing_alpha=float(opts.get("smoothing_alpha", 0.55)),
            )
    except AutoReframeError as exc:
        raise RenderError(str(exc)[:2000]) from exc

    ctx.stage("verify", 0.90, "recorded reframe telemetry in verify.json")
    return {
        "kind": AUTO_REFRAME_KIND,
        "files": ["output.mp4", "verify.json"],
        "duration_ms": report.output_duration_ms,
        "source_duration_ms": report.source_duration_ms,
        "reframe": plan_to_dict(report.plan),
        "usage": [],
    }


# ---------- HTTP routes ----------


@router.get("/v1/reframe/status")
def get_reframe_status(tenant_id: TenantId) -> dict[str, Any]:
    """Report availability of MediaPipe (Apache-2.0), the built-in active-speaker detector, and FFmpeg."""
    _ = tenant_id
    return reframe_status()


@router.post("/v1/reframe", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def create_reframe(
    body: ReframeRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")] = None,
) -> JobOut:
    """Queue an asynchronous face-tracking 9:16 auto-reframe job for a tenant-owned landscape video."""
    from video_studio.studio_api import queue

    settings = get_settings()
    try:
        check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "30"}
        ) from exc

    if body.detector == "mediapipe":
        try:
            resolve_face_detector("mediapipe")
        except ReframeDetectorUnavailableError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "mediapipe face detector is unavailable; install mediapipe (Apache-2.0) or use detector='auto'",
            ) from exc

    options: dict[str, Any] = {
        "detector": body.detector,
        "output_width": body.output_width,
        "output_height": body.output_height,
        "fps": body.fps,
        "sample_fps": body.sample_fps,
        "min_face_ratio": body.min_face_ratio,
        "min_hold_s": body.min_hold_s,
        "max_pan_px_per_sec": body.max_pan_px_per_sec,
        "deadband_px": body.deadband_px,
        "smoothing_alpha": body.smoothing_alpha,
    }

    if body.source_upload_id is not None:
        upload = db.scalar(
            select(Upload).where(
                Upload.id == body.source_upload_id,
                Upload.tenant_id == tenant_id,
                Upload.deleted_at.is_(None),
            )
        )
        if upload is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
        if upload.status != UploadStatus.READY:
            raise HTTPException(status.HTTP_409_CONFLICT, f"upload is not ready ({upload.status.value})")
        if ingest.upload_kind(upload.filename) != "video":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "auto-reframe requires a video upload")
        options["source_upload_id"] = str(upload.id)
        topic = f"reframe:{upload.filename}"
    else:
        assert body.source_job_id is not None
        src_job = db.scalar(
            select(Job).where(
                Job.id == body.source_job_id,
                Job.tenant_id == tenant_id,
                Job.purged_at.is_(None),
            )
        )
        if src_job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source job not found")
        if src_job.status != JobStatus.SUCCEEDED:
            raise HTTPException(status.HTTP_409_CONFLICT, "source job has not succeeded")
        if settings.storage_backend != "s3" and _locate_source_job_mp4(settings, tenant_id, src_job.id) is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "source job has no video output")
        options["source_job_id"] = str(src_job.id)
        topic = f"reframe:{src_job.topic}"

    out = queue(
        db,
        tenant_id,
        kind=AUTO_REFRAME_KIND,
        topic=topic,
        options=options,
        idempotency_key=idempotency_key,
    )
    audit("reframe.queued", job_id=str(out.id), detector=body.detector)
    return out


@router.get("/v1/reframe", response_model=list[JobOut])
def list_reframes(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: datetime | None = None,
) -> list[JobOut]:
    """List this tenant's auto-reframe jobs, newest first."""
    stmt = select(Job).where(
        Job.tenant_id == tenant_id,
        Job.kind == AUTO_REFRAME_KIND,
        Job.purged_at.is_(None),
    )
    if before is not None:
        stmt = stmt.where(Job.created_at < before)
    rows = db.scalars(stmt.order_by(Job.created_at.desc()).limit(limit)).all()
    return [JobOut.model_validate(row, from_attributes=True) for row in rows]


@router.get("/v1/reframe/{job_id}", response_model=ReframeJobOut)
def get_reframe(
    job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    wait_s: Annotated[int, Query(ge=0, le=30)] = 0,
) -> ReframeJobOut:
    """Fetch one tenant-owned auto-reframe job with its reframe telemetry, verify.json, and signed download links."""
    job = _owned_reframe_job(db, tenant_id, job_id)
    if wait_s > 0 and job.status not in TERMINAL:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            time.sleep(0.25)
            db.expire_all()
            job = _owned_reframe_job(db, tenant_id, job_id)
            if job.status in TERMINAL:
                break
    return _reframe_job_out(job, get_settings())


@router.get("/v1/reframe/{job_id}/verify")
def get_reframe_verify(
    job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Return the recorded verify.json telemetry for a succeeded tenant-owned auto-reframe job."""
    job = _owned_reframe_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "reframe job has not succeeded")
    payload = _read_verify_json(get_settings(), tenant_id, job_id)
    if payload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "verify.json not found")
    return payload


@router.get("/v1/reframe/{job_id}/files/{filename}")
def download_reframe_file(
    job_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download output.mp4 or verify.json from a succeeded tenant-owned auto-reframe job."""
    if Path(filename).name != filename or filename not in ALLOWED_REFRAME_FILES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    job = _owned_reframe_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "reframe job has not succeeded")
    s = get_settings()
    base = job_dir(s.data_dir, tenant_id, job_id).resolve()
    path = base / filename
    if path.is_symlink() or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    resolved = path.resolve()
    if not resolved.is_relative_to(base):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return FileResponse(resolved, media_type=media_type, filename=filename)
