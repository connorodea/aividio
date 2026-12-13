"""Durable Serve Asset Registry API (`/v1/serve/*`).

Exposes durable hosted asset metadata (dimensions, codec, bytes, SHA-256, signed/CDN URLs,
retention TTL) for finished renders and ingest transforms, with strict tenant isolation
(cross-tenant resources always answer 404).

Routes:
  GET    /v1/serve/assets               List durable assets for the authenticated tenant
  GET    /v1/serve/assets/{asset_id}    Inspect one durable asset with fresh signed/CDN URL
  DELETE /v1/serve/assets/{asset_id}    Delete a durable asset and its stored bytes
  GET    /v1/serve/renders/{render_id}  Inspect durable assets and delivery receipts for a render job
  GET    /v1/serve/media/{token}        Download a durable serve asset using its signed token
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from PIL import Image
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import (
    DestinationDelivery,
    Job,
    JobStatus,
    ServeAsset,
    utcnow,
)
from video_studio.ingest import clean_filename, ffprobe
from video_studio.objectstore import from_settings
from video_studio.storage import DOWNLOADABLE, SigningError, available_downloads, job_dir, sign, verify

router = APIRouter()
log = logging.getLogger(__name__)

SERVE_TOKEN_KIND = "serve_asset"  # noqa: S105


def serve_asset_dir(data_dir: Path, tenant_id: uuid.UUID, asset_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "serve" / str(asset_id)


def serve_s3_key(tenant_id: uuid.UUID, asset_id: uuid.UUID, filename: str) -> str:
    safe = clean_filename(filename)
    return f"tenants/{tenant_id}/serve/{asset_id}/{safe}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_fps(stream: dict[str, Any]) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = str(stream.get(key) or "0/1")
        num_s, _, den_s = raw.partition("/")
        try:
            num = float(num_s)
            den = float(den_s or 1.0)
            if den <= 0:
                continue
            val = num / den
        except ValueError:
            continue
        if 0.1 <= val <= 240.0:
            return round(val, 3)
    return None


def probe_asset_metadata(path: Path, content_type: str) -> dict[str, Any]:
    """Extract codec, dimension, duration, and fps metadata from a local media file."""
    meta: dict[str, Any] = {
        "width": None,
        "height": None,
        "duration_ms": None,
        "fps": None,
        "video_codec": None,
        "audio_codec": None,
    }
    if content_type.startswith("image/"):
        try:
            with Image.open(path) as im:
                meta["width"], meta["height"] = im.size
                meta["video_codec"] = (im.format or "").lower() or None
        except Exception:
            log.debug("could not inspect image %s", path, exc_info=True)
        return meta

    if content_type.startswith(("video/", "audio/")):
        try:
            info = ffprobe(path)
        except Exception:
            log.debug("ffprobe failed for serve asset %s", path, exc_info=True)
            return meta
        fmt = info.get("format") or {}
        streams = info.get("streams") or []
        v_streams = [
            s
            for s in streams
            if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
        ]
        a_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if v_streams:
            v = v_streams[0]
            meta["width"] = int(v.get("width") or 0) or None
            meta["height"] = int(v.get("height") or 0) or None
            meta["video_codec"] = v.get("codec_name")
            meta["fps"] = _parse_fps(v)
        if a_streams:
            meta["audio_codec"] = a_streams[0].get("codec_name")
        dur_raw = fmt.get("duration")
        if dur_raw is None and v_streams:
            dur_raw = v_streams[0].get("duration")
        if dur_raw is None and a_streams:
            dur_raw = a_streams[0].get("duration")
        try:
            if dur_raw not in (None, "", "N/A"):
                meta["duration_ms"] = max(0, round(float(dur_raw) * 1000))
        except (TypeError, ValueError):
            pass
    return meta


def build_signed_url(settings: Settings, asset: ServeAsset) -> str | None:
    """Return a fresh time-limited signed URL for reading `asset`."""
    if asset.deleted_at is not None:
        return None
    if asset.storage_backend == "s3" and settings.storage_backend == "s3":
        try:
            return from_settings(settings).presigned_get(asset.storage_key, settings.signed_url_ttl_s, asset.filename)
        except Exception:
            log.warning("serve asset %s: could not generate S3 presigned URL", asset.id, exc_info=True)
            return None
    try:
        token = sign(
            settings.signing_secret,
            asset.tenant_id,
            asset.id,
            asset.filename,
            settings.signed_url_ttl_s,
            kind=SERVE_TOKEN_KIND,
        )
    except SigningError:
        return None
    return f"{settings.public_base_url.rstrip('/')}/v1/serve/media/{token}"


def register_serve_asset(
    db: Session,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    source_path: Path,
    filename: str,
    content_type: str | None = None,
    kind: str = "render",
    job_id: uuid.UUID | None = None,
    upload_id: uuid.UUID | None = None,
    retention_ttl_s: int | None = None,
    meta: dict[str, Any] | None = None,
) -> ServeAsset:
    """Persist a durable copy of `source_path` and register a `ServeAsset` row."""
    if not source_path.is_file():
        raise FileNotFoundError(f"source file not found: {source_path}")
    safe_name = clean_filename(filename)
    resolved_ct = (
        content_type or DOWNLOADABLE.get(safe_name) or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    )
    asset_id = uuid.uuid4()
    dest_dir = serve_asset_dir(settings.data_dir, tenant_id, asset_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / safe_name
    try:
        os.link(source_path, dest_path)
    except OSError:
        shutil.copy2(source_path, dest_path)

    size_bytes = dest_path.stat().st_size
    sha256 = _sha256_file(dest_path)
    probed = probe_asset_metadata(dest_path, resolved_ct)

    storage_backend = settings.storage_backend
    storage_key = serve_s3_key(tenant_id, asset_id, safe_name)
    if storage_backend == "s3":
        from_settings(settings).put_file(storage_key, dest_path, resolved_ct)

    now = utcnow()
    effective_ttl = retention_ttl_s if retention_ttl_s is not None else settings.serve_default_retention_ttl_s
    expires_at = now + timedelta(seconds=effective_ttl) if effective_ttl is not None else None
    cdn_base = (settings.cdn_base_url or "").strip().rstrip("/")
    cdn_url = f"{cdn_base}/{storage_key}" if cdn_base else None

    row = ServeAsset(
        id=asset_id,
        tenant_id=tenant_id,
        job_id=job_id,
        upload_id=upload_id,
        kind=kind,
        filename=safe_name,
        content_type=resolved_ct,
        storage_backend=storage_backend,
        storage_key=storage_key,
        size_bytes=size_bytes,
        sha256=sha256,
        width=probed["width"],
        height=probed["height"],
        duration_ms=probed["duration_ms"],
        fps=probed["fps"],
        video_codec=probed["video_codec"],
        audio_codec=probed["audio_codec"],
        cdn_url=cdn_url,
        retention_ttl_s=effective_ttl,
        expires_at=expires_at,
        meta=dict(meta or {}),
        created_at=now,
    )
    db.add(row)
    db.flush()
    return row


def delete_serve_asset_files(settings: Settings, asset: ServeAsset) -> None:
    """Remove the durable asset's stored local directory and S3 object when applicable."""
    shutil.rmtree(serve_asset_dir(settings.data_dir, asset.tenant_id, asset.id), ignore_errors=True)
    if asset.storage_backend == "s3" and settings.storage_backend == "s3":
        try:
            from_settings(settings).delete_prefix(f"tenants/{asset.tenant_id}/serve/{asset.id}/")
        except Exception:
            log.warning("serve asset %s: S3 cleanup failed", asset.id, exc_info=True)


def expire_serve_assets(db: Session, settings: Settings, tenant_id: uuid.UUID | None = None) -> int:
    """Soft-delete and remove files for durable Serve assets past their retention `expires_at`."""
    now = utcnow()
    q = select(ServeAsset).where(
        ServeAsset.deleted_at.is_(None),
        ServeAsset.expires_at.is_not(None),
        ServeAsset.expires_at <= now,
    )
    if tenant_id is not None:
        q = q.where(ServeAsset.tenant_id == tenant_id)
    rows = db.scalars(q).all()
    for row in rows:
        delete_serve_asset_files(settings, row)
        row.deleted_at = now
    if rows:
        db.flush()
    return len(rows)


class ServeAssetOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID | None
    upload_id: uuid.UUID | None
    kind: str
    filename: str
    content_type: str
    storage_backend: str
    size_bytes: int
    sha256: str
    width: int | None
    height: int | None
    duration_ms: int | None
    fps: float | None
    video_codec: str | None
    audio_codec: str | None
    url: str | None
    signed_url: str | None
    cdn_url: str | None
    signed_url_ttl_s: int
    retention_ttl_s: int | None
    expires_at: datetime | None
    expired: bool
    meta: dict[str, Any]
    created_at: datetime


class ServeDeliverySummaryOut(BaseModel):
    id: uuid.UUID
    destination_id: uuid.UUID
    source_file: str
    status: str
    attempts: int
    remote_key: str | None
    remote_url: str | None
    last_status_code: int | None
    last_error: str | None
    receipt: dict[str, Any] | None
    delivered_at: datetime | None
    created_at: datetime


class ServeRenderOut(BaseModel):
    render_id: uuid.UUID
    job_status: str
    assets: list[ServeAssetOut]
    deliveries: list[ServeDeliverySummaryOut]


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def asset_to_out(asset: ServeAsset, settings: Settings) -> ServeAssetOut:
    now = utcnow()
    exp = _as_utc(asset.expires_at)
    is_expired = exp is not None and exp <= now
    signed_url = None if is_expired else build_signed_url(settings, asset)
    primary_url = (asset.cdn_url or signed_url) if not is_expired else None
    return ServeAssetOut(
        id=asset.id,
        job_id=asset.job_id,
        upload_id=asset.upload_id,
        kind=asset.kind,
        filename=asset.filename,
        content_type=asset.content_type,
        storage_backend=asset.storage_backend,
        size_bytes=asset.size_bytes,
        sha256=asset.sha256,
        width=asset.width,
        height=asset.height,
        duration_ms=asset.duration_ms,
        fps=asset.fps,
        video_codec=asset.video_codec,
        audio_codec=asset.audio_codec,
        url=primary_url,
        signed_url=signed_url,
        cdn_url=asset.cdn_url,
        signed_url_ttl_s=settings.signed_url_ttl_s,
        retention_ttl_s=asset.retention_ttl_s,
        expires_at=asset.expires_at,
        expired=is_expired,
        meta=dict(asset.meta or {}),
        created_at=asset.created_at,
    )


def _owned_asset(db: Session, tenant_id: uuid.UUID, asset_id: uuid.UUID) -> ServeAsset:
    row = db.scalar(
        select(ServeAsset).where(
            ServeAsset.id == asset_id,
            ServeAsset.tenant_id == tenant_id,
            ServeAsset.deleted_at.is_(None),
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "serve asset not found")
    return row


@router.get("/v1/serve/assets", response_model=list[ServeAssetOut])
def list_serve_assets(
    tenant_id: TenantId,
    db: DbSession,
    kind: Annotated[str | None, Query(max_length=32)] = None,
    job_id: Annotated[uuid.UUID | None, Query()] = None,
    include_expired: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ServeAssetOut]:
    """List durable hosted assets belonging to the authenticated tenant, newest first."""
    settings = get_settings()
    now = utcnow()
    q = select(ServeAsset).where(ServeAsset.tenant_id == tenant_id, ServeAsset.deleted_at.is_(None))
    if kind is not None:
        q = q.where(ServeAsset.kind == kind)
    if job_id is not None:
        q = q.where(ServeAsset.job_id == job_id)
    if not include_expired:
        q = q.where(or_(ServeAsset.expires_at.is_(None), ServeAsset.expires_at > now))
    rows = db.scalars(q.order_by(ServeAsset.created_at.desc()).limit(limit)).all()
    return [asset_to_out(row, settings) for row in rows]


@router.get("/v1/serve/assets/{asset_id}", response_model=ServeAssetOut)
def get_serve_asset(asset_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ServeAssetOut:
    """Return durable metadata and signed/CDN URLs for one tenant-owned Serve asset."""
    row = _owned_asset(db, tenant_id, asset_id)
    return asset_to_out(row, get_settings())


@router.delete("/v1/serve/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_serve_asset(asset_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Response:
    """Delete one tenant-owned durable Serve asset and its underlying stored file."""
    row = _owned_asset(db, tenant_id, asset_id)
    settings = get_settings()
    delete_serve_asset_files(settings, row)
    row.deleted_at = utcnow()
    db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/v1/serve/renders/{render_id}", response_model=ServeRenderOut)
def get_serve_render(render_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ServeRenderOut:
    """Look up durable Serve assets and destination delivery receipts for one render job."""
    job = db.scalar(select(Job).where(Job.id == render_id, Job.tenant_id == tenant_id))
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "render job not found")

    settings = get_settings()
    assets = list(
        db.scalars(
            select(ServeAsset)
            .where(
                ServeAsset.tenant_id == tenant_id,
                ServeAsset.job_id == job.id,
                ServeAsset.deleted_at.is_(None),
            )
            .order_by(ServeAsset.created_at.asc())
        ).all()
    )

    # Auto-register finished job output on first lookup if not yet registered in serve_assets.
    if not assets and job.status == JobStatus.SUCCEEDED and job.purged_at is None:
        jdir = job_dir(settings.data_dir, tenant_id, job.id)
        primary_file = (job.result or {}).get("file")
        candidates: list[str] = []
        if isinstance(primary_file, str) and (jdir / primary_file).is_file():
            candidates.append(primary_file)
        else:
            candidates.extend(available_downloads(jdir, only_existing=True))
        for fname in candidates:
            fpath = jdir / fname
            if fpath.is_file() and not fpath.is_symlink():
                assets.append(
                    register_serve_asset(
                        db,
                        settings,
                        tenant_id=tenant_id,
                        source_path=fpath,
                        filename=fname,
                        kind="render" if fname == primary_file or fname.startswith("output.") else "artifact",
                        job_id=job.id,
                    )
                )

    deliveries = list(
        db.scalars(
            select(DestinationDelivery)
            .where(
                DestinationDelivery.tenant_id == tenant_id,
                DestinationDelivery.job_id == job.id,
            )
            .order_by(DestinationDelivery.created_at.asc())
        ).all()
    )

    return ServeRenderOut(
        render_id=job.id,
        job_status=job.status.value,
        assets=[asset_to_out(a, settings) for a in assets],
        deliveries=[
            ServeDeliverySummaryOut(
                id=d.id,
                destination_id=d.destination_id,
                source_file=d.source_file,
                status=d.status,
                attempts=d.attempts,
                remote_key=d.remote_key,
                remote_url=d.remote_url,
                last_status_code=d.last_status_code,
                last_error=d.last_error,
                receipt=d.receipt,
                delivered_at=d.delivered_at,
                created_at=d.created_at,
            )
            for d in deliveries
        ],
    )


@router.get("/v1/serve/media/{token}")
def serve_media(token: str) -> FileResponse:
    """Stream a durable Serve asset file authorized by its signed token."""
    settings = get_settings()
    try:
        tenant_id, asset_id, name = verify(settings.signing_secret, token, kind=SERVE_TOKEN_KIND)
    except SigningError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    path = serve_asset_dir(settings.data_dir, tenant_id, asset_id) / name
    if not path.is_file() or path.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "serve asset file not found")
    media_type = DOWNLOADABLE.get(name) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=name)
