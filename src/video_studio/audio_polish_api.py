"""Authenticated HTTP routes and worker runners for Audio Polish (VS-08-010).

Endpoints:
  GET  /v1/audio-polish/capabilities              available backends (loudnorm, RNNoise, DeepFilterNet, showwaves)
  POST /v1/audio-polish/measure                   measure EBU R128 loudness on an owned upload or job
  POST /v1/audio-polish/normalize                 queue two-pass -14 LUFS loudness normalization (202 JobOut)
  POST /v1/audio-polish/denoise                   queue process-isolated speech noise removal (202 JobOut)
  POST /v1/audio-polish/waveform                  queue audio-led 9:16 MP4 with optional waveform overlay (202 JobOut)
  GET  /v1/audio-polish/jobs/{job_id}/verify      read verify.json (including loudnorm telemetry) for an owned job
  GET  /v1/audio-polish/jobs/{job_id}/files/{fn}  download an output artifact for an owned audio-polish job
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import audio_polish, ingest
from video_studio.api import DbSession, JobOut, TenantId
from video_studio.compute_quota import (
    ComputeConcurrencyExceeded,
    acquire_cpu_slot,
    raise_cpu_concurrency_http_error,
)
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Tenant, Upload, UploadStatus, session_scope, utcnow
from video_studio.observability import audit
from video_studio.render import RenderError
from video_studio.spend import cpu_ops_limit
from video_studio.storage import check_writable, job_dir

if TYPE_CHECKING:
    from video_studio.studio.jobs import Context

router = APIRouter(prefix="/v1/audio-polish")

NORMALIZE_KIND = "audio_polish_normalize"
DENOISE_KIND = "audio_polish_denoise"
WAVEFORM_KIND = "audio_polish_waveform"
AUDIO_POLISH_JOB_KINDS = frozenset({NORMALIZE_KIND, DENOISE_KIND, WAVEFORM_KIND})

_PRIMARY_JOB_MEDIA = ("output.mp4", "output.mov", "output.m4a", "output.wav")
_SUPPORTED_OUTPUT_FORMATS = ("auto", "wav", "mp4", "m4a")


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoudnessMeasureIn(_StrictIn):
    upload_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    target_lufs: float = Field(default=audio_polish.DEFAULT_TARGET_LUFS, ge=-70.0, le=-5.0)
    true_peak_db: float = Field(default=audio_polish.DEFAULT_TRUE_PEAK_DBTP, ge=-9.0, le=0.0)
    tolerance_lu: float = Field(default=audio_polish.DEFAULT_TOLERANCE_LU, gt=0.0, le=5.0)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> LoudnessMeasureIn:
        if (self.upload_id is None) == (self.job_id is None):
            raise ValueError("provide exactly one of upload_id or job_id")
        return self


class NormalizeRequest(_StrictIn):
    upload_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    target_lufs: float = Field(default=audio_polish.DEFAULT_TARGET_LUFS, ge=-70.0, le=-5.0)
    true_peak_db: float = Field(default=audio_polish.DEFAULT_TRUE_PEAK_DBTP, ge=-9.0, le=0.0)
    tolerance_lu: float = Field(default=audio_polish.DEFAULT_TOLERANCE_LU, gt=0.0, le=5.0)
    output_format: Literal["auto", "wav", "mp4", "m4a"] = "auto"

    @model_validator(mode="after")
    def _exactly_one_source(self) -> NormalizeRequest:
        if (self.upload_id is None) == (self.job_id is None):
            raise ValueError("provide exactly one of upload_id or job_id")
        return self


class DenoiseRequest(_StrictIn):
    upload_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    backend: Literal["auto", "rnnoise", "deepfilternet", "fft", "nlmeans"] = "auto"
    noise_floor_db: float = Field(default=-25.0, ge=-80.0, le=-20.0)
    mix: float = Field(default=1.0, gt=0.0, le=1.0)
    highpass_hz: int = Field(default=80, ge=20, le=400)
    normalize: bool = True
    target_lufs: float = Field(default=audio_polish.DEFAULT_TARGET_LUFS, ge=-70.0, le=-5.0)
    true_peak_db: float = Field(default=audio_polish.DEFAULT_TRUE_PEAK_DBTP, ge=-9.0, le=0.0)
    tolerance_lu: float = Field(default=audio_polish.DEFAULT_TOLERANCE_LU, gt=0.0, le=5.0)
    output_format: Literal["auto", "wav", "mp4", "m4a"] = "auto"

    @model_validator(mode="after")
    def _exactly_one_source(self) -> DenoiseRequest:
        if (self.upload_id is None) == (self.job_id is None):
            raise ValueError("provide exactly one of upload_id or job_id")
        return self


class WaveformOverlayIn(_StrictIn):
    width: int = Field(default=960, ge=16, le=3840)
    height: int = Field(default=220, ge=16, le=3840)
    mode: Literal["line", "p2p", "cline", "point"] = "cline"
    color_hex: str = Field(default="#38BDF8", pattern=r"^#[0-9A-Fa-f]{6}$")
    opacity: float = Field(default=0.90, gt=0.0, le=1.0)
    position: Literal["bottom", "center", "top"] = "bottom"
    margin_y: int = Field(default=260, ge=0, le=3840)
    fps: Literal[24, 25, 30, 60] = 30

    @model_validator(mode="after")
    def _even_dims(self) -> WaveformOverlayIn:
        if self.width % 2 != 0 or self.height % 2 != 0:
            raise ValueError("waveform width and height must be even integers")
        return self


class WaveformRequest(_StrictIn):
    upload_id: uuid.UUID
    background_upload_id: uuid.UUID | None = None
    background_hex: str = Field(default="#0B1020", pattern=r"^#[0-9A-Fa-f]{6}$")
    video_width: int = Field(default=1080, ge=64, le=3840)
    video_height: int = Field(default=1920, ge=64, le=3840)
    waveform_enabled: bool = True
    waveform: WaveformOverlayIn | None = None
    fps: Literal[24, 25, 30, 60] = 30
    normalize: bool = True
    denoise: bool = False
    denoise_backend: Literal["auto", "rnnoise", "deepfilternet", "fft", "nlmeans"] = "auto"
    denoise_noise_floor_db: float = Field(default=-25.0, ge=-80.0, le=-20.0)
    denoise_mix: float = Field(default=1.0, gt=0.0, le=1.0)
    denoise_highpass_hz: int = Field(default=80, ge=20, le=400)

    @model_validator(mode="after")
    def _check_dimensions(self) -> WaveformRequest:
        if self.video_width % 2 != 0 or self.video_height % 2 != 0:
            raise ValueError("video_width and video_height must be even integers")
        if self.waveform_enabled:
            wf = self.waveform or WaveformOverlayIn(fps=self.fps)
            if wf.width > self.video_width or wf.height > self.video_height:
                raise ValueError("waveform dimensions must not exceed video dimensions")
        return self


# ---------- tenant-isolated source resolution ----------


def _tenants_root(settings: Settings) -> Path:
    return settings.data_dir / "tenants"


def _tenant_cpu_limit(tenant_id: uuid.UUID) -> int:
    settings = get_settings()
    plan_name = "free"
    try:
        with session_scope() as db:
            tenant = db.get(Tenant, tenant_id)
            if tenant is not None:
                plan_name = tenant.plan
    except Exception:
        plan_name = "free"
    return cpu_ops_limit(settings, plan_name)


def _owned_ready_upload(db: Session, tenant_id: uuid.UUID, upload_id: uuid.UUID) -> Upload:
    upload = db.scalar(
        select(Upload).where(
            Upload.id == upload_id,
            Upload.tenant_id == tenant_id,
            Upload.deleted_at.is_(None),
        )
    )
    if upload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if upload.status != UploadStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, "upload is not ready")
    return upload


def _owned_succeeded_job(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id))
    if job is None or job.purged_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "job has not succeeded")
    return job


def _resolve_upload_file(
    db: Session, settings: Settings, tenant_id: uuid.UUID, upload_id: uuid.UUID
) -> tuple[Path, str]:
    upload = _owned_ready_upload(db, tenant_id, upload_id)
    rel = Path("uploads") / str(upload.id) / "source"
    try:
        path = audio_polish.resolve_tenant_media_path(
            _tenants_root(settings),
            tenant_id,
            rel,
            session=db,
            upload_id=upload.id,
            must_exist=True,
        )
    except audio_polish.TenantMediaNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload media not found") from exc
    return path, upload.filename


def _resolve_job_media_file(
    db: Session, settings: Settings, tenant_id: uuid.UUID, job_id: uuid.UUID
) -> tuple[Path, str]:
    job = _owned_succeeded_job(db, tenant_id, job_id)
    candidates: list[str] = []
    res = job.result or {}
    if isinstance(res.get("file"), str):
        candidates.append(res["file"])
    for fname in _PRIMARY_JOB_MEDIA:
        if fname not in candidates:
            candidates.append(fname)
    for fname in candidates:
        if Path(fname).name != fname:
            continue
        rel = Path("jobs") / str(job.id) / fname
        try:
            path = audio_polish.resolve_tenant_media_path(
                _tenants_root(settings),
                tenant_id,
                rel,
                session=db,
                job_id=job.id,
                must_exist=True,
            )
            return path, fname
        except audio_polish.TenantMediaNotFoundError:
            continue
    raise HTTPException(status.HTTP_404_NOT_FOUND, "job output media not found")


def _validate_backend_available(backend: str) -> None:
    if backend == "rnnoise":
        ok, reason = audio_polish.rnnoise_available()
        if not ok:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"denoise backend 'rnnoise' is unavailable: {reason}",
            )
    elif backend == "deepfilternet":
        ok, reason = audio_polish.deepfilternet_available()
        if not ok:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"denoise backend 'deepfilternet' is unavailable: {reason}",
            )


def _output_filename(src_path: Path, src_name: str, output_format: str) -> str:
    if output_format != "auto":
        return f"output.{output_format}"
    try:
        probe = audio_polish._probe_json(src_path, timeout_s=30)
        has_video = any(s.get("codec_type") == "video" for s in probe.get("streams") or ())
    except audio_polish.AudioPolishError:
        has_video = Path(src_name).suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}
    return "output.mp4" if has_video else "output.wav"


def _persist_output_upload(tenant_id: uuid.UUID, settings: Settings, path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    with session_scope() as db:
        upload = Upload(
            tenant_id=tenant_id,
            filename=path.name[:200],
            content_type=ctype,
            size_bytes=size,
            received_bytes=size,
            status=UploadStatus.READY,
            sha256=sha,
            completed_at=utcnow(),
        )
        db.add(upload)
        db.flush()
        dest = ingest.source_path(settings.data_dir, tenant_id, upload.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        return {
            "id": str(upload.id),
            "filename": path.name,
            "kind": ingest.upload_kind(path.name),
            "content_type": ctype,
            "size_bytes": size,
            "sha256": sha,
        }


def _resolve_worker_source(
    tenant_id: uuid.UUID,
    settings: Settings,
    *,
    upload_id: str | None = None,
    job_id: str | None = None,
) -> tuple[Path, str]:
    with session_scope() as db:
        try:
            if upload_id:
                return _resolve_upload_file(db, settings, tenant_id, uuid.UUID(upload_id))
            if job_id:
                return _resolve_job_media_file(db, settings, tenant_id, uuid.UUID(job_id))
        except HTTPException as exc:
            raise RenderError(str(exc.detail)) from exc
    raise RenderError("missing audio polish source reference")


def _write_verify_metadata(verify_path: Path, extra: dict[str, Any]) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    if verify_path.is_file():
        existing = json.loads(verify_path.read_text(encoding="utf-8"))
    existing.update(extra)
    with audio_polish._atomic_sibling_path(verify_path) as tmp:
        tmp.write_text(json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return existing


# ---------- worker runners (registered in studio/jobs.py RUNNERS) ----------


def run_audio_polish_normalize(ctx: Context) -> dict[str, Any]:
    opts = ctx.options
    ctx.stage("prepare", 0.05, "resolving media source")
    src_path, src_name = _resolve_worker_source(
        ctx.job.tenant_id,
        ctx.settings,
        upload_id=opts.get("upload_id"),
        job_id=opts.get("job_id"),
    )
    out_name = _output_filename(src_path, src_name, str(opts.get("output_format", "auto")))
    ctx.dir.mkdir(parents=True, exist_ok=True)
    out_path = ctx.dir / out_name
    verify_path = ctx.dir / "verify.json"

    ctx.stage("normalize", 0.25, "normalizing loudness to target LUFS")
    try:
        res = audio_polish.normalize_loudness(
            src_path,
            out_path,
            target_i=float(opts.get("target_lufs", audio_polish.DEFAULT_TARGET_LUFS)),
            target_tp=float(opts.get("true_peak_db", audio_polish.DEFAULT_TRUE_PEAK_DBTP)),
            tolerance_lu=float(opts.get("tolerance_lu", audio_polish.DEFAULT_TOLERANCE_LU)),
            timeout_s=min(ctx.timeout, 240),
        )
        duration_ms = audio_polish._probe_duration_ms(out_path, timeout_s=60)
        audio_polish.update_verify_json(verify_path, res)
    except (audio_polish.AudioPolishError, ValueError) as exc:
        raise RenderError(str(exc)[:2000]) from exc

    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    size_bytes = out_path.stat().st_size
    _write_verify_metadata(
        verify_path,
        {
            "kind": NORMALIZE_KIND,
            "file": out_name,
            "duration_ms": duration_ms,
            "size_bytes": size_bytes,
            "sha256": sha,
        },
    )
    ctx.stage("persist", 0.90, "persisting output asset")
    asset = _persist_output_upload(ctx.job.tenant_id, ctx.settings, out_path)
    return {
        "kind": NORMALIZE_KIND,
        "file": out_name,
        "files": [out_name, "verify.json"],
        "sha256": sha,
        "size_bytes": size_bytes,
        "duration_ms": duration_ms,
        "loudnorm": audio_polish.loudnorm_verify_dict(res),
        "asset": asset,
        "usage": [],
    }


def run_audio_polish_denoise(ctx: Context) -> dict[str, Any]:
    opts = ctx.options
    ctx.stage("prepare", 0.05, "resolving media source")
    src_path, src_name = _resolve_worker_source(
        ctx.job.tenant_id,
        ctx.settings,
        upload_id=opts.get("upload_id"),
        job_id=opts.get("job_id"),
    )
    out_name = _output_filename(src_path, src_name, str(opts.get("output_format", "auto")))
    ctx.dir.mkdir(parents=True, exist_ok=True)
    out_path = ctx.dir / out_name
    verify_path = ctx.dir / "verify.json"

    cfg = audio_polish.DenoiseConfig(
        backend=opts.get("backend", "auto"),
        rnnoise_model_path=audio_polish.resolve_rnnoise_model(),
        noise_floor_db=float(opts.get("noise_floor_db", -25.0)),
        mix=float(opts.get("mix", 1.0)),
        highpass_hz=int(opts.get("highpass_hz", 80)),
    )
    do_norm = bool(opts.get("normalize", True))
    target_i = float(opts.get("target_lufs", audio_polish.DEFAULT_TARGET_LUFS))
    target_tp = float(opts.get("true_peak_db", audio_polish.DEFAULT_TRUE_PEAK_DBTP))
    tolerance_lu = float(opts.get("tolerance_lu", audio_polish.DEFAULT_TOLERANCE_LU))

    ctx.stage("denoise", 0.25, f"denoising audio ({cfg.backend})")
    try:
        denoise_res = audio_polish.denoise_audio(src_path, out_path, config=cfg, timeout_s=min(ctx.timeout, 240))
        if do_norm:
            ctx.stage("normalize", 0.65, "normalizing denoised audio")
            loud_res = audio_polish.normalize_loudness(
                out_path,
                out_path,
                target_i=target_i,
                target_tp=target_tp,
                tolerance_lu=tolerance_lu,
                timeout_s=min(ctx.timeout, 240),
            )
        else:
            measured = audio_polish.measure_loudness(out_path, target_i=target_i, target_tp=target_tp, timeout_s=120)
            loud_res = audio_polish.LoudnessResult(
                before=measured,
                after=measured,
                target_i=target_i,
                tolerance_lu=tolerance_lu,
                passed=measured.within_tolerance(target_i, tolerance_lu),
            )
        duration_ms = audio_polish._probe_duration_ms(out_path, timeout_s=60)
        audio_polish.update_verify_json(verify_path, loud_res)
    except (audio_polish.AudioPolishError, ValueError) as exc:
        raise RenderError(str(exc)[:2000]) from exc

    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    size_bytes = out_path.stat().st_size
    denoise_info = {
        "backend_used": denoise_res.backend_used,
        "license": denoise_res.license,
        "process_isolated": denoise_res.process_isolated,
        "duration_ms": denoise_res.duration_ms,
    }
    _write_verify_metadata(
        verify_path,
        {
            "kind": DENOISE_KIND,
            "file": out_name,
            "duration_ms": duration_ms,
            "size_bytes": size_bytes,
            "sha256": sha,
            "denoise": denoise_info,
        },
    )
    ctx.stage("persist", 0.90, "persisting output asset")
    asset = _persist_output_upload(ctx.job.tenant_id, ctx.settings, out_path)
    return {
        "kind": DENOISE_KIND,
        "file": out_name,
        "files": [out_name, "verify.json"],
        "sha256": sha,
        "size_bytes": size_bytes,
        "duration_ms": duration_ms,
        "denoise": denoise_info,
        "loudnorm": audio_polish.loudnorm_verify_dict(loud_res),
        "asset": asset,
        "usage": [],
    }


def run_audio_polish_waveform(ctx: Context) -> dict[str, Any]:
    opts = ctx.options
    ctx.stage("prepare", 0.05, "resolving audio and background media")
    audio_path, _ = _resolve_worker_source(
        ctx.job.tenant_id,
        ctx.settings,
        upload_id=opts.get("upload_id"),
    )
    bg_path: Path | None = None
    if opts.get("background_upload_id"):
        bg_path, _ = _resolve_worker_source(
            ctx.job.tenant_id,
            ctx.settings,
            upload_id=opts.get("background_upload_id"),
        )

    wf_cfg: audio_polish.WaveformOverlayConfig | None = None
    if bool(opts.get("waveform_enabled", True)):
        raw_wf = opts.get("waveform") or {}
        wf_cfg = audio_polish.WaveformOverlayConfig(
            width=int(raw_wf.get("width", 960)),
            height=int(raw_wf.get("height", 220)),
            mode=raw_wf.get("mode", "cline"),
            color_hex=str(raw_wf.get("color_hex", "#38BDF8")),
            opacity=float(raw_wf.get("opacity", 0.90)),
            position=raw_wf.get("position", "bottom"),
            margin_y=int(raw_wf.get("margin_y", 260)),
            fps=int(raw_wf.get("fps", opts.get("fps", 30))),
        )

    dn_cfg: audio_polish.DenoiseConfig | None = None
    if bool(opts.get("denoise", False)):
        dn_cfg = audio_polish.DenoiseConfig(
            backend=opts.get("denoise_backend", "auto"),
            rnnoise_model_path=audio_polish.resolve_rnnoise_model(),
            noise_floor_db=float(opts.get("denoise_noise_floor_db", -25.0)),
            mix=float(opts.get("denoise_mix", 1.0)),
            highpass_hz=int(opts.get("denoise_highpass_hz", 80)),
        )

    ctx.dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = ctx.dir / "output.mp4"
    verify_path = ctx.dir / "verify.json"

    ctx.stage("render", 0.25, "rendering audio-led MP4")
    try:
        report = audio_polish.render_waveform_video(
            audio_path,
            out_mp4,
            background_video_or_image=bg_path,
            background_hex=str(opts.get("background_hex", "#0B1020")),
            video_width=int(opts.get("video_width", 1080)),
            video_height=int(opts.get("video_height", 1920)),
            waveform=wf_cfg,
            fps=int(opts.get("fps", 30)),
            normalize=bool(opts.get("normalize", True)),
            denoise=dn_cfg,
            verify_json_path=verify_path,
            timeout_s=min(ctx.timeout, 300),
        )
    except (audio_polish.AudioPolishError, ValueError) as exc:
        raise RenderError(str(exc)[:2000]) from exc

    sha = hashlib.sha256(out_mp4.read_bytes()).hexdigest()
    size_bytes = out_mp4.stat().st_size
    extra_meta: dict[str, Any] = {
        "kind": WAVEFORM_KIND,
        "file": "output.mp4",
        "width": report.width,
        "height": report.height,
        "fps": report.fps,
        "video_codec": report.video_codec,
        "audio_codec": report.audio_codec,
        "input_duration_ms": report.input_duration_ms,
        "duration_ms": report.output_duration_ms,
        "size_bytes": size_bytes,
        "sha256": sha,
        "waveform_enabled": report.waveform_enabled,
    }
    if report.denoise is not None:
        extra_meta["denoise"] = {
            "backend_used": report.denoise.backend_used,
            "license": report.denoise.license,
            "process_isolated": report.denoise.process_isolated,
            "duration_ms": report.denoise.duration_ms,
        }
    _write_verify_metadata(verify_path, extra_meta)

    ctx.stage("persist", 0.90, "persisting output MP4")
    asset = _persist_output_upload(ctx.job.tenant_id, ctx.settings, out_mp4)
    out: dict[str, Any] = {
        **extra_meta,
        "files": ["output.mp4", "verify.json"],
        "loudnorm": audio_polish.loudnorm_verify_dict(report.loudness) if report.loudness is not None else None,
        "asset": asset,
        "usage": [],
    }
    return out


# ---------- HTTP routes ----------


@router.get("/capabilities")
def get_capabilities(tenant_id: TenantId) -> dict[str, Any]:
    """Report available audio polish engines, FFmpeg filters, licenses, and loudness defaults."""
    _ = tenant_id
    return audio_polish.audio_polish_capabilities()


@router.post("/measure")
async def measure_audio_loudness(
    body: LoudnessMeasureIn,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Measure EBU R128 integrated loudness of a tenant-owned upload or finished job."""
    settings = get_settings()
    if body.upload_id is not None:
        src_path, src_name = _resolve_upload_file(db, settings, tenant_id, body.upload_id)
        source_kind, source_id = "upload", str(body.upload_id)
    else:
        assert body.job_id is not None
        src_path, src_name = _resolve_job_media_file(db, settings, tenant_id, body.job_id)
        source_kind, source_id = "job", str(body.job_id)

    limit = _tenant_cpu_limit(tenant_id)
    try:
        with acquire_cpu_slot(tenant_id, limit=limit, operation="audio_polish_measure"):
            measurement = await run_in_threadpool(
                audio_polish.measure_loudness,
                src_path,
                target_i=body.target_lufs,
                target_tp=body.true_peak_db,
            )
    except ComputeConcurrencyExceeded as exc:
        raise_cpu_concurrency_http_error(exc)
    except audio_polish.AudioPolishError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    return {
        "source_kind": source_kind,
        "source_id": source_id,
        "filename": src_name,
        "loudness": measurement.to_dict(target_i=body.target_lufs, tolerance_lu=body.tolerance_lu),
    }


@router.post("/normalize", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def normalize_audio_job(
    body: NormalizeRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")] = None,
) -> JobOut:
    """Queue two-pass EBU R128 loudness normalization (-14 LUFS +/- 1.0) on a tenant-owned upload or job."""
    from video_studio.studio_api import queue

    settings = get_settings()
    if body.upload_id is not None:
        _resolve_upload_file(db, settings, tenant_id, body.upload_id)
    else:
        assert body.job_id is not None
        _resolve_job_media_file(db, settings, tenant_id, body.job_id)

    try:
        check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "30"}
        ) from exc

    options: dict[str, Any] = {
        "upload_id": str(body.upload_id) if body.upload_id else None,
        "job_id": str(body.job_id) if body.job_id else None,
        "target_lufs": body.target_lufs,
        "true_peak_db": body.true_peak_db,
        "tolerance_lu": body.tolerance_lu,
        "output_format": body.output_format,
    }
    out = queue(
        db,
        tenant_id,
        kind=NORMALIZE_KIND,
        topic=f"audio-polish:normalize:{body.target_lufs:g}LUFS",
        options=options,
        idempotency_key=idempotency_key,
    )
    audit("audio_polish.normalize_queued", job_id=str(out.id), target_lufs=body.target_lufs)
    return out


@router.post("/denoise", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def denoise_audio_job(
    body: DenoiseRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")] = None,
) -> JobOut:
    """Queue process-isolated speech noise removal (RNNoise / DeepFilterNet / FFT) on a tenant-owned upload or job."""
    from video_studio.studio_api import queue

    _validate_backend_available(body.backend)
    settings = get_settings()
    if body.upload_id is not None:
        _resolve_upload_file(db, settings, tenant_id, body.upload_id)
    else:
        assert body.job_id is not None
        _resolve_job_media_file(db, settings, tenant_id, body.job_id)

    try:
        check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "30"}
        ) from exc

    options: dict[str, Any] = {
        "upload_id": str(body.upload_id) if body.upload_id else None,
        "job_id": str(body.job_id) if body.job_id else None,
        "backend": body.backend,
        "noise_floor_db": body.noise_floor_db,
        "mix": body.mix,
        "highpass_hz": body.highpass_hz,
        "normalize": body.normalize,
        "target_lufs": body.target_lufs,
        "true_peak_db": body.true_peak_db,
        "tolerance_lu": body.tolerance_lu,
        "output_format": body.output_format,
    }
    out = queue(
        db,
        tenant_id,
        kind=DENOISE_KIND,
        topic=f"audio-polish:denoise:{body.backend}",
        options=options,
        idempotency_key=idempotency_key,
    )
    audit("audio_polish.denoise_queued", job_id=str(out.id), backend=body.backend)
    return out


@router.post("/waveform", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def waveform_video_job(
    body: WaveformRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")] = None,
) -> JobOut:
    """Queue an audio-led MP4 render with optional waveform overlay, denoise, and -14 LUFS loudness normalization."""
    from video_studio.studio_api import queue

    if body.denoise:
        _validate_backend_available(body.denoise_backend)
    settings = get_settings()
    _resolve_upload_file(db, settings, tenant_id, body.upload_id)
    if body.background_upload_id is not None:
        _resolve_upload_file(db, settings, tenant_id, body.background_upload_id)

    try:
        check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "30"}
        ) from exc

    options: dict[str, Any] = {
        "upload_id": str(body.upload_id),
        "background_upload_id": str(body.background_upload_id) if body.background_upload_id else None,
        "background_hex": body.background_hex,
        "video_width": body.video_width,
        "video_height": body.video_height,
        "waveform_enabled": body.waveform_enabled,
        "waveform": (body.waveform.model_dump(mode="json") if body.waveform is not None else None),
        "fps": body.fps,
        "normalize": body.normalize,
        "denoise": body.denoise,
        "denoise_backend": body.denoise_backend,
        "denoise_noise_floor_db": body.denoise_noise_floor_db,
        "denoise_mix": body.denoise_mix,
        "denoise_highpass_hz": body.denoise_highpass_hz,
    }
    out = queue(
        db,
        tenant_id,
        kind=WAVEFORM_KIND,
        topic=f"audio-polish:waveform:{body.video_width}x{body.video_height}",
        options=options,
        idempotency_key=idempotency_key,
    )
    audit("audio_polish.waveform_queued", job_id=str(out.id), waveform_enabled=body.waveform_enabled)
    return out


@router.get("/jobs/{job_id}/verify")
def get_job_verify(
    job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Return the parsed verify.json (including loudnorm telemetry) for a tenant-owned finished job."""
    job = _owned_succeeded_job(db, tenant_id, job_id)
    settings = get_settings()
    try:
        verify_path = audio_polish.resolve_tenant_media_path(
            _tenants_root(settings),
            tenant_id,
            Path("jobs") / str(job.id) / "verify.json",
            session=db,
            job_id=job.id,
            must_exist=True,
        )
    except audio_polish.TenantMediaNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "verify.json not found") from exc

    try:
        payload = json.loads(verify_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "corrupt verify.json") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "corrupt verify.json")
    return payload


@router.get("/jobs/{job_id}/files/{filename}")
def download_audio_polish_file(
    job_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download an output artifact from a tenant-owned audio-polish job."""
    if Path(filename).name != filename or filename in {"", ".", ".."}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")

    job = db.scalar(
        select(Job).where(
            Job.id == job_id,
            Job.tenant_id == tenant_id,
            Job.kind.in_(AUDIO_POLISH_JOB_KINDS),
        )
    )
    if job is None or job.purged_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "job has not succeeded")

    allowed = set((job.result or {}).get("files") or []) | {"verify.json"}
    if filename not in allowed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")

    settings = get_settings()
    raw_path = job_dir(settings.data_dir, tenant_id, job_id) / filename
    if raw_path.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    try:
        path = audio_polish.resolve_tenant_media_path(
            _tenants_root(settings),
            tenant_id,
            Path("jobs") / str(job.id) / filename,
            session=db,
            job_id=job.id,
            must_exist=True,
        )
    except audio_polish.TenantMediaNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found") from exc

    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=filename)
