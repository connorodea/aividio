"""Generic HTTP API and worker execution for single-purpose media tools (src/video_studio/tools/).

Endpoints:
  GET  /v1/tools                              list registered media tools and their JSON schemas
  GET  /v1/tools/{name}                       inspect one media tool
  POST /v1/tools/{name}/runs                  validate and queue an async tool run (202 JobOut)
  GET  /v1/tools/runs/{job_id}/files/{name}   download a tool output file (Bearer auth; signed links: /v1/media/{tok})
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import shutil
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import asset_library as al
from video_studio import ingest
from video_studio.api import DbSession, DownloadLinks, JobOut, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope, utcnow
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.providers.netguard import require_public_https
from video_studio.render import RenderError
from video_studio.storage import SigningError, check_writable, job_dir
from video_studio.storage import sign as sign_download
from video_studio.tools.base import Tool, ToolInputError
from video_studio.tools.registry import TOOLS, get_tool
from video_studio.tools.video_basic import _validate_params

if TYPE_CHECKING:
    from video_studio.studio.jobs import Context

log = logging.getLogger(__name__)
router = APIRouter()

TOOL_RUN_KIND = "tool_run"
MAX_URL_DOWNLOAD_BYTES = 256 * 1024 * 1024
_ASSET_UPLOAD_SUFFIXES = frozenset(
    {".mp4", ".mov", ".webm", ".mkv", ".wav", ".mp3", ".m4a", ".flac", ".png", ".jpg", ".jpeg", ".webp"}
)


# ---------- schemas ----------


class ToolOut(BaseModel):
    name: str
    category: str
    summary: str
    inputs: dict[str, str]
    params_schema: dict[str, Any]
    license: str
    needs_consent: bool
    needs_rights: bool
    available: bool
    unavailable_reason: str = ""


class ConsentAttestation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: str = Field(min_length=1, max_length=200)
    when: datetime
    scope: str = Field(min_length=1, max_length=500)


class ToolRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, str] = Field(default_factory=dict, description="input key -> upload id, asset name, or https URL")
    params: dict[str, Any] = Field(default_factory=dict)
    consent_attestation: ConsentAttestation | None = None
    rights_attestation: str | None = Field(default=None, min_length=1, max_length=500)


def _describe(tool: Tool) -> ToolOut:
    ok, reason = tool.available()
    return ToolOut(
        name=tool.name,
        category=tool.category,
        summary=tool.summary,
        inputs=dict(tool.inputs),
        params_schema=dict(tool.params_schema),
        license=tool.license,
        needs_consent=bool(tool.needs_consent),
        needs_rights=bool(tool.needs_rights),
        available=bool(ok),
        unavailable_reason=reason or "",
    )


def _get_or_404(name: str, *, tenant_id: uuid.UUID | None = None, settings: Settings | None = None) -> Tool:
    if name not in TOOLS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown tool: {name}")
    return get_tool(name, tenant_id=tenant_id, settings=settings)


# ---------- signed file links (via storage.sign / storage.verify with kind=TOOL_RUN_KIND) ----------


def tool_job_files(job: Job, tenant_id: uuid.UUID) -> DownloadLinks:
    """Build signed download links for every output file written by a finished `tool_run` job."""
    s = get_settings()
    files = list((job.result or {}).get("files") or [])
    base = s.public_base_url.rstrip("/")
    try:
        links = {}
        for name in files:
            tok = sign_download(s.signing_secret, tenant_id, job.id, name, s.signed_url_ttl_s, kind=TOOL_RUN_KIND)
            links[name] = f"{base}/v1/media/{tok}"
    except SigningError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "downloads are not configured") from exc
    return DownloadLinks(expires_in=s.signed_url_ttl_s, files=links)


# ---------- input reference validation & resolution ----------


def _try_uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _validate_input_ref(db: Session, tenant_id: uuid.UUID, settings: Settings, key: str, ref: str) -> dict[str, str]:
    """Validate one caller-supplied input reference against tenant ownership and SSRF rules."""
    val = ref.strip()
    if not val:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"inputs.{key}: input reference cannot be empty")
    if val.startswith(("http://", "https://")):
        try:
            require_public_https(val)
        except ProviderError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"inputs.{key}: {exc}") from exc
        return {"kind": "url", "value": val}

    if val.startswith("asset:"):
        name = val[6:]
        return _check_asset_ref(tenant_id, settings, key, name)

    raw_uid = val[7:] if val.startswith("upload:") else val
    uid = _try_uuid(raw_uid)
    if uid is not None:
        upload = db.scalar(
            select(Upload).where(Upload.id == uid, Upload.tenant_id == tenant_id, Upload.deleted_at.is_(None))
        )
        if upload is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"inputs.{key}: upload not found")
        if upload.status != UploadStatus.READY:
            raise HTTPException(status.HTTP_409_CONFLICT, f"inputs.{key}: upload is not ready ({upload.status.value})")
        return {"kind": "upload", "value": str(uid)}

    if val.startswith("upload:"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"inputs.{key}: invalid upload id")
    return _check_asset_ref(tenant_id, settings, key, val)


def _check_asset_ref(tenant_id: uuid.UUID, settings: Settings, key: str, name: str) -> dict[str, str]:
    if Path(name).name != name or name in {"", ".", ".."}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"inputs.{key}: invalid asset name")
    clip = al.library_dir(settings.data_dir, tenant_id) / name
    if not clip.is_file() or clip.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"inputs.{key}: asset not found")
    return {"kind": "asset", "value": name}


def _download_url(url: str, dest_dir: Path, key: str) -> Path:
    require_public_https(url)
    url_name = Path(urlsplit(url).path).name
    suffix = Path(url_name).suffix[:12] if url_name else ""
    if not suffix or any(c in suffix for c in ("/", "\\", "..", " ")):
        suffix = ".bin"
    dest = dest_dir / f"in_{key}{suffix}"
    total = 0
    with httpx.stream("GET", url, follow_redirects=False, timeout=120) as resp:
        if resp.is_error:
            raise RuntimeError(f"failed to fetch input '{key}' URL: HTTP {resp.status_code}")
        with dest.open("wb") as fh:
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > MAX_URL_DOWNLOAD_BYTES:
                    raise RuntimeError(f"input '{key}' URL exceeds {MAX_URL_DOWNLOAD_BYTES} byte limit")
                fh.write(chunk)
    return dest


def _resolve_inputs(
    tenant_id: uuid.UUID, settings: Settings, refs: dict[str, dict[str, str]], scratch: Path
) -> dict[str, Path]:
    resolved: dict[str, Path] = {}
    for key, spec in refs.items():
        kind, value = spec["kind"], spec["value"]
        if kind == "upload":
            uid = uuid.UUID(value)
            with session_scope() as db:
                upload = db.get(Upload, uid)
                if upload is None or upload.tenant_id != tenant_id or upload.status != UploadStatus.READY:
                    raise ToolInputError([{"path": f"inputs.{key}", "message": "upload is no longer available"}])
                orig_name = upload.filename
            path = ingest.source_path(settings.data_dir, tenant_id, uid)
            if not path.exists() and settings.storage_backend == "s3":
                from video_studio.objectstore import from_settings, upload_key

                from_settings(settings).get_file(upload_key(tenant_id, uid), path)
            if not path.is_file():
                raise ToolInputError([{"path": f"inputs.{key}", "message": "uploaded file is missing"}])
            # Give ffmpeg a helpful file extension via hardlink/symlink in scratch when source has none.
            suffix = Path(orig_name).suffix
            if suffix and not path.suffix:
                alias = scratch / f"in_{key}{suffix}"
                shutil.copy2(path, alias)
                resolved[key] = alias
            else:
                resolved[key] = path
        elif kind == "asset":
            clip = al.library_dir(settings.data_dir, tenant_id) / value
            if not clip.is_file() or clip.is_symlink():
                raise ToolInputError([{"path": f"inputs.{key}", "message": "asset is no longer available"}])
            resolved[key] = clip
        elif kind == "url":
            resolved[key] = _download_url(value, scratch, key)
        else:
            raise ToolInputError([{"path": f"inputs.{key}", "message": f"unsupported input kind {kind!r}"}])
    return resolved


def _persist_output_assets(tenant_id: uuid.UUID, settings: Settings, files: list[Path]) -> list[dict[str, Any]]:
    """Persist compatible tool outputs as tenant-owned Upload assets so downstream tool/studio runs can reuse them."""
    assets: list[dict[str, Any]] = []
    with session_scope() as db:
        for path in files:
            if not path.is_file():
                continue
            size = path.stat().st_size
            suffix = path.suffix.lower()
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if suffix in _ASSET_UPLOAD_SUFFIXES:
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
                assets.append(
                    {
                        "id": str(upload.id),
                        "filename": path.name,
                        "kind": ingest.upload_kind(path.name),
                        "content_type": ctype,
                        "size_bytes": size,
                        "sha256": sha,
                    }
                )
            else:
                assets.append(
                    {
                        "id": None,
                        "filename": path.name,
                        "kind": "artifact",
                        "content_type": ctype,
                        "size_bytes": size,
                        "sha256": sha,
                    }
                )
    return assets


# ---------- worker entry point (called via video_studio.studio.jobs.RUNNERS["tool_run"]) ----------


def run_tool_context(ctx: Context) -> dict[str, Any]:
    """Execute one claimed `tool_run` job through the shared `studio.jobs` runner registry."""
    opts = ctx.options
    tool_name = str(opts.get("tool") or "")
    params = dict(opts.get("params") or {})
    input_refs = dict(opts.get("inputs") or {})
    out_dir = ctx.dir
    out_dir.mkdir(parents=True, exist_ok=True)

    ctx.stage("prepare", 0.05, f"preparing {tool_name}")
    try:
        if tool_name not in TOOLS:
            raise ToolInputError([{"path": "tool", "message": f"unknown tool: {tool_name}"}])
        tool = get_tool(tool_name, tenant_id=ctx.job.tenant_id, settings=ctx.settings)
        if hasattr(tool, "bind_job"):
            tool.bind_job(ctx.job.tenant_id, ctx.job.id, ctx.settings)
        ok, reason = tool.available()
        if not ok:
            raise RenderError(f"tool {tool_name} unavailable: {reason}")
        work_dir = out_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="tool-in-", dir=work_dir) as scratch_str:
            resolved = _resolve_inputs(ctx.job.tenant_id, ctx.settings, input_refs, Path(scratch_str))
            tool.validate(resolved, params)
            ctx.stage("run", 0.25, f"running {tool_name}")
            output = tool.run(resolved, params, out_dir)
    except (RenderError, ProviderError):
        raise
    except (ToolInputError, RuntimeError) as exc:
        raise RenderError(str(exc)[:2000]) from exc

    ctx.stage("persist", 0.85, "persisting output assets")
    out_files = [f for f in output.files if f.is_file()]
    assets = _persist_output_assets(ctx.job.tenant_id, ctx.settings, out_files)
    result: dict[str, Any] = {
        "tool": tool_name,
        "data": output.data,
        "files": [f.name for f in out_files],
        "assets": assets,
        "ai_generated": bool(tool.needs_consent or output.data.get("ai_generated")),
        "usage": [],
    }
    if opts.get("consent_attestation"):
        result["consent_attestation"] = opts["consent_attestation"]
    if opts.get("rights_attestation"):
        result["rights_attestation"] = opts["rights_attestation"]
    dur_s = output.data.get("output_duration_s") or output.data.get("duration_s")
    if isinstance(dur_s, (int, float)) and dur_s > 0:
        result["duration_ms"] = round(float(dur_s) * 1000)
    return result


# ---------- HTTP routes ----------


@router.get("/v1/tools", response_model=list[ToolOut])
def list_tools(
    tenant_id: TenantId,
    category: Annotated[Literal["video", "audio", "image"] | None, Query()] = None,
) -> list[ToolOut]:
    """List all registered single-purpose media tools and their parameter JSON Schemas."""
    _ = tenant_id
    items = [_describe(get_tool(name)) for name in sorted(TOOLS)]
    if category is not None:
        items = [item for item in items if item.category == category]
    return items


@router.get("/v1/tools/{name}", response_model=ToolOut)
def get_tool_detail(name: str, tenant_id: TenantId) -> ToolOut:
    """Return metadata, accepted inputs, availability, and parameter JSON Schema for one tool."""
    _ = tenant_id
    return _describe(_get_or_404(name))


@router.post("/v1/tools/{name}/runs", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def run_tool(
    name: str,
    body: ToolRunRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")] = None,
) -> JobOut:
    """Queue an asynchronous run of a media tool on the worker (tenant-scoped, quota-checked)."""
    from video_studio.studio_api import queue

    settings = get_settings()
    tool = _get_or_404(name, tenant_id=tenant_id, settings=settings)
    ok, reason = tool.available()
    if not ok:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"tool '{name}' is unavailable: {reason}")
    if tool.needs_consent and body.consent_attestation is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"tool '{name}' requires consent_attestation (who, when, scope)",
        )
    if tool.needs_rights and not body.rights_attestation:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"tool '{name}' requires rights_attestation",
        )
    if tool.inputs and not body.inputs and not (name == "talking-photo" and body.params.get("presenter_id")):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"tool '{name}' requires inputs: {', '.join(sorted(tool.inputs))}",
        )
    try:
        _validate_params(body.params, tool.params_schema)
        tool.validate_input_keys(body.inputs.keys())
        tool.validate_params(body.params)
    except ToolInputError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    try:
        check_writable(settings.data_dir)
    except OSError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "30"}
        ) from exc

    validated_inputs = {k: _validate_input_ref(db, tenant_id, settings, k, ref) for k, ref in body.inputs.items()}
    options: dict[str, Any] = {
        "tool": name,
        "inputs": validated_inputs,
        "params": body.params,
    }
    if body.consent_attestation is not None:
        options["consent_attestation"] = body.consent_attestation.model_dump(mode="json")
    if body.rights_attestation is not None:
        options["rights_attestation"] = body.rights_attestation

    out = queue(
        db,
        tenant_id,
        kind=TOOL_RUN_KIND,
        topic=f"tool:{name}",
        options=options,
        idempotency_key=idempotency_key,
    )
    audit("tool.run_queued", tool=name, job_id=str(out.id))
    return out


@router.get("/v1/tools/runs/{job_id}/files/{filename}")
def download_tool_file(
    job_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download one output file from a finished tool run for the authenticated tenant."""
    s = get_settings()
    if Path(filename).name != filename or filename in {"", ".", ".."}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")

    job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id, Job.kind == TOOL_RUN_KIND))
    if job is None or job.purged_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "job has not succeeded")
    allowed_files = set((job.result or {}).get("files") or [])
    if filename not in allowed_files:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    path = job_dir(s.data_dir, tenant_id, job_id) / filename
    if not path.is_file() or path.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=filename)
