"""Tenant media library: upload images, video clips, RGBA logos, and background music for job reuse.

Every item is stored under a strict UUID-only key (`tenants/<tenant_uuid>/media/<media_uuid>/source`)
both in the local cache and in any S3-compatible `ObjectStore`, validated from magic bytes plus
Pillow / isolated `ffprobe` before storage, gated by per-plan quotas and mandatory user rights
attestation, isolated across tenants with strict 404 semantics, and staged into canonical `Timeline`
scene visuals, RGBA corner watermark overlays (`OverlayFx(blend="alpha")`), and ducked music beds
(`MusicFx(duck=True)`).
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, UnidentifiedImageError

from video_studio import ingest, quotas
from video_studio.objectstore import ObjectStore
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import render, verify_output
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    EffectAsset,
    Effects,
    Item,
    MusicFx,
    OverlayFx,
    Provenance,
    Timeline,
    VisualClip,
)

MediaCategory = Literal[
    "image",
    "clip",
    "logo",
    "music",
    "transition",
    "overlay",
    "sound_effect",
    "intro",
    "outro",
    "watermark",
]
MEDIA_CATEGORIES: Final[tuple[MediaCategory, ...]] = (
    "image",
    "clip",
    "logo",
    "music",
    "transition",
    "overlay",
    "sound_effect",
    "intro",
    "outro",
    "watermark",
)
CHANNEL_ASSET_CATEGORIES: Final[tuple[MediaCategory, ...]] = (
    "transition",
    "overlay",
    "music",
    "sound_effect",
    "intro",
    "outro",
    "watermark",
)

LicenseBasis = Literal["customer-owned", "cleared-commercial-license", "public-domain"]
LICENSE_BASES: Final[tuple[LicenseBasis, ...]] = (
    "customer-owned",
    "cleared-commercial-license",
    "public-domain",
)

LogoCorner = Literal["top-left", "top-right", "bottom-left", "bottom-right"]
LOGO_CORNERS: Final[tuple[LogoCorner, ...]] = ("top-left", "top-right", "bottom-left", "bottom-right")

MB: Final[int] = quotas.MB
MAX_IMAGE_PIXELS: Final[int] = 25_000_000
MIN_AV_DURATION_MS: Final[int] = 500
PROBE_TIMEOUT_S: Final[int] = ingest.PROBE_TIMEOUT_S

_SCRUBBED_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_IMAGE_FORMATS: Final[dict[str, tuple[str, str, str]]] = {
    "png": ("PNG", "image/png", ".png"),
    "jpeg": ("JPEG", "image/jpeg", ".jpg"),
    "webp": ("WEBP", "image/webp", ".webp"),
}
_AUDIO_CONTENT_TYPES: Final[dict[str, tuple[str, str]]] = {
    "flac": ("audio/flac", ".flac"),
    "wav": ("audio/wav", ".wav"),
    "mp3": ("audio/mpeg", ".mp3"),
    "mov": ("audio/mp4", ".m4a"),
}


class MediaLibraryError(Exception):
    """Base error for tenant media library operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class MediaLibraryNotFoundError(MediaLibraryError):
    """404 error raised for missing, deleted, cross-tenant, traversal, or symlinked media items."""

    status_code: int = 404


class MediaLibraryTamperError(MediaLibraryNotFoundError):
    """404 error raised when stored media bytes fail size or SHA-256 verification."""

    status_code: int = 404


class MediaRightsAttestationError(MediaLibraryError):
    """422 error raised when an upload lacks a valid timezone-aware user rights attestation."""

    status_code: int = 422


class MediaLibraryValidationError(MediaLibraryError):
    """422 error raised when uploaded media fails magic-byte, stream, codec, or dimension checks."""

    status_code: int = 422


class MediaLibraryQuotaError(MediaLibraryError):
    """413/429 error raised when an upload exceeds per-file, duration, item-count, or storage caps."""

    status_code: int = 429


@dataclass(frozen=True, slots=True)
class MediaPlanLimit:
    """Plan-scoped size, duration, item-count, and total library byte limits."""

    plan_name: Literal["free", "creator", "pro", "business", "self_hosted"]
    max_image_bytes: int
    max_logo_bytes: int
    max_clip_bytes: int
    max_music_bytes: int
    max_clip_seconds: int
    max_music_seconds: int
    max_library_bytes: int
    max_items: int

    def max_bytes_for(self, category: MediaCategory) -> int:
        if category == "image":
            return self.max_image_bytes
        if category in ("logo", "watermark"):
            return self.max_logo_bytes
        if category in ("clip", "transition", "intro", "outro", "overlay"):
            return self.max_clip_bytes
        if category in ("music", "sound_effect"):
            return self.max_music_bytes
        raise MediaLibraryValidationError("unsupported media category")


MEDIA_PLAN_LIMITS: Final[dict[str, MediaPlanLimit]] = {
    "free": MediaPlanLimit(
        plan_name="free",
        max_image_bytes=15 * MB,
        max_logo_bytes=10 * MB,
        max_clip_bytes=quotas.PLANS["free"].max_upload_bytes,
        max_music_bytes=50 * MB,
        max_clip_seconds=quotas.PLANS["free"].max_upload_seconds,
        max_music_seconds=180,
        max_library_bytes=quotas.PLANS["free"].max_upload_storage_bytes,
        max_items=50,
    ),
    "creator": MediaPlanLimit(
        plan_name="creator",
        max_image_bytes=30 * MB,
        max_logo_bytes=15 * MB,
        max_clip_bytes=quotas.PLANS["creator"].max_upload_bytes,
        max_music_bytes=100 * MB,
        max_clip_seconds=quotas.PLANS["creator"].max_upload_seconds,
        max_music_seconds=300,
        max_library_bytes=quotas.PLANS["creator"].max_upload_storage_bytes,
        max_items=200,
    ),
    "pro": MediaPlanLimit(
        plan_name="pro",
        max_image_bytes=50 * MB,
        max_logo_bytes=25 * MB,
        max_clip_bytes=quotas.PLANS["pro"].max_upload_bytes,
        max_music_bytes=ingest.MAX_AUDIO_BYTES,
        max_clip_seconds=quotas.PLANS["pro"].max_upload_seconds,
        max_music_seconds=600,
        max_library_bytes=quotas.PLANS["pro"].max_upload_storage_bytes,
        max_items=500,
    ),
    "business": MediaPlanLimit(
        plan_name="business",
        max_image_bytes=100 * MB,
        max_logo_bytes=50 * MB,
        max_clip_bytes=quotas.PLANS["business"].max_upload_bytes,
        max_music_bytes=ingest.MAX_AUDIO_BYTES,
        max_clip_seconds=quotas.PLANS["business"].max_upload_seconds,
        max_music_seconds=quotas.PLANS["business"].max_upload_seconds,
        max_library_bytes=quotas.PLANS["business"].max_upload_storage_bytes,
        max_items=5000,
    ),
    "self_hosted": MediaPlanLimit(
        plan_name="self_hosted",
        max_image_bytes=100 * MB,
        max_logo_bytes=50 * MB,
        max_clip_bytes=quotas.PLANS["self_hosted"].max_upload_bytes,
        max_music_bytes=ingest.MAX_AUDIO_BYTES,
        max_clip_seconds=quotas.PLANS["self_hosted"].max_upload_seconds,
        max_music_seconds=quotas.PLANS["self_hosted"].max_upload_seconds,
        max_library_bytes=quotas.PLANS["self_hosted"].max_upload_storage_bytes,
        max_items=5000,
    ),
}


@dataclass(frozen=True, slots=True)
class RightsAttestation:
    """Explicit rights attestation required for every tenant media library upload."""

    rights_attested: bool
    attested_by: str
    attested_at: datetime
    license_basis: LicenseBasis = "customer-owned"
    attribution: str | None = None

    def validate(self) -> RightsAttestation:
        return validate_rights_attestation(self)

    def to_provenance(self, media_id: uuid.UUID | str) -> Provenance:
        checked = self.validate()
        parsed_id = _parse_uuid_or_404(media_id)
        license_tag = (
            f"{checked.license_basis};attested_by={checked.attested_by};attested_at={checked.attested_at.isoformat()}"
        )
        return Provenance(
            source="tenant-media-library",
            license=license_tag,
            author=checked.attribution or checked.attested_by,
            upload_id=str(parsed_id),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rights_attested": self.rights_attested,
            "attested_by": self.attested_by,
            "attested_at": self.attested_at.isoformat(),
            "license_basis": self.license_basis,
            "attribution": self.attribution,
        }


def validate_rights_attestation(attestation: RightsAttestation | None) -> RightsAttestation:
    """Validate rights attestation strictly; raises MediaRightsAttestationError (422) on failure."""
    if attestation is None or not isinstance(attestation, RightsAttestation):
        raise MediaRightsAttestationError("explicit rights attestation is required")
    if type(attestation.rights_attested) is not bool or attestation.rights_attested is not True:
        raise MediaRightsAttestationError("rights_attested must be True")
    if not isinstance(attestation.attested_by, str) or not attestation.attested_by.strip():
        raise MediaRightsAttestationError("attested_by must be a non-empty string")
    if (
        not isinstance(attestation.attested_at, datetime)
        or attestation.attested_at.tzinfo is None
        or attestation.attested_at.utcoffset() is None
    ):
        raise MediaRightsAttestationError("attested_at must be a timezone-aware datetime")
    if attestation.license_basis not in LICENSE_BASES:
        raise MediaRightsAttestationError(f"license_basis must be one of {', '.join(LICENSE_BASES)}")

    clean_by = re.sub(r"[\r\n;]+", " ", attestation.attested_by).strip()[:160]
    if not clean_by:
        raise MediaRightsAttestationError("attested_by must contain printable characters")
    clean_attr: str | None = None
    if attestation.attribution is not None:
        stripped = re.sub(r"[\r\n]+", " ", str(attestation.attribution)).strip()[:160]
        clean_attr = stripped or None
    return RightsAttestation(
        rights_attested=True,
        attested_by=clean_by,
        attested_at=attestation.attested_at,
        license_basis=attestation.license_basis,
        attribution=clean_attr,
    )


@dataclass(frozen=True, slots=True)
class MediaItem:
    """Catalog record for a tenant's uploaded library asset."""

    media_id: uuid.UUID
    tenant_id: uuid.UUID
    category: MediaCategory
    filename: str
    object_key: str
    content_type: str
    canonical_ext: str
    container: str
    size_bytes: int
    sha256: str
    width: int | None
    height: int | None
    duration_ms: int | None
    has_alpha: bool
    video_codec: str | None
    audio_codec: str | None
    sample_rate: int | None
    channels: int | None
    tags: tuple[str, ...]
    attestation: RightsAttestation
    provenance_json: dict[str, Any]
    created_at: datetime

    def to_provenance(self) -> Provenance:
        return Provenance.model_validate(self.provenance_json)

    def timeline_asset_kind(self) -> Literal["image", "video", "audio"]:
        if self.category in ("image", "logo", "watermark") or (self.category == "overlay" and self.video_codec is None):
            return "image"
        if self.category in ("clip", "transition", "intro", "outro", "overlay"):
            return "video"
        return "audio"

    def to_dict(self) -> dict[str, Any]:
        return {
            "media_id": str(self.media_id),
            "tenant_id": str(self.tenant_id),
            "category": self.category,
            "filename": self.filename,
            "object_key": self.object_key,
            "content_type": self.content_type,
            "canonical_ext": self.canonical_ext,
            "container": self.container,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "width": self.width,
            "height": self.height,
            "duration_ms": self.duration_ms,
            "has_alpha": self.has_alpha,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "tags": list(self.tags),
            "attestation": self.attestation.to_dict(),
            "provenance": self.provenance_json,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class LibrarySceneSpec:
    """Scene slice referencing an uploaded tenant library image, logo, or video clip."""

    media_id: uuid.UUID | str
    duration_ms: int
    motion: Literal["none", "zoom_in", "zoom_out"] = "none"


@dataclass(frozen=True, slots=True)
class JobMediaRenderResult:
    """Verified output summary for a job rendered with tenant media library assets."""

    output_path: Path
    timeline_path: Path
    verify_path: Path
    timeline: Timeline
    verify_summary: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _ProbedMedia:
    content_type: str
    canonical_ext: str
    container: str
    width: int | None
    height: int | None
    duration_ms: int | None
    has_alpha: bool
    video_codec: str | None
    audio_codec: str | None
    sample_rate: int | None
    channels: int | None


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _SCRUBBED_ENV_KEYS if k in os.environ}


def _parse_uuid_or_404(raw: uuid.UUID | str) -> uuid.UUID:
    if isinstance(raw, uuid.UUID):
        return raw
    if not isinstance(raw, str):
        raise MediaLibraryNotFoundError("media item not found")
    cleaned = raw.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise MediaLibraryNotFoundError("media item not found")
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError:
        raise MediaLibraryNotFoundError("media item not found") from None
    if str(parsed) != cleaned.lower():
        raise MediaLibraryNotFoundError("media item not found")
    return parsed


def media_object_key(tenant_id: uuid.UUID | str, media_id: uuid.UUID | str) -> str:
    """Build strict UUID-only object key: tenants/<tenant_uuid>/media/<media_uuid>/source."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    m_uuid = _parse_uuid_or_404(media_id)
    return f"tenants/{t_uuid}/media/{m_uuid}/source"


def media_object_prefix(tenant_id: uuid.UUID | str, media_id: uuid.UUID | str) -> str:
    """Build strict UUID-only object prefix for ObjectStore.delete_prefix."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    m_uuid = _parse_uuid_or_404(media_id)
    return f"tenants/{t_uuid}/media/{m_uuid}/"


def _normalize_tags(tags: Sequence[str] | None) -> tuple[str, ...]:
    if not tags:
        return ()
    cleaned: set[str] = set()
    for raw in tags:
        token = re.sub(r"[^a-z0-9_-]+", "-", str(raw).strip().lower()).strip("-")
        if token:
            cleaned.add(token[:64])
    return tuple(sorted(cleaned)[:32])


def _resolve_plan_limit(plan_name: str, override: MediaPlanLimit | None) -> MediaPlanLimit:
    if override is not None:
        return override
    limit = MEDIA_PLAN_LIMITS.get(plan_name)
    if limit is None:
        raise MediaLibraryValidationError("unsupported subscription plan")
    return limit


def _check_no_symlinks_under(storage_root: Path, relative_parts: Sequence[str], *, create_dirs: bool) -> Path:
    if storage_root.exists() and storage_root.is_symlink():
        raise MediaLibraryNotFoundError("media item not found")
    if create_dirs:
        storage_root.mkdir(parents=True, exist_ok=True)
    if not storage_root.exists():
        return storage_root.joinpath(*relative_parts)

    root_resolved = storage_root.resolve()
    cur = storage_root
    for idx, part in enumerate(relative_parts):
        cur = cur / part
        if cur.is_symlink():
            raise MediaLibraryNotFoundError("media item not found")
        is_last = idx == len(relative_parts) - 1
        if create_dirs and not is_last:
            cur.mkdir(parents=True, exist_ok=True)
        if cur.exists() and not cur.resolve().is_relative_to(root_resolved):
            raise MediaLibraryNotFoundError("media item not found")
    return cur


def _safe_media_source_path(
    storage_root: Path,
    tenant_id: uuid.UUID,
    media_id: uuid.UUID,
    *,
    create_dirs: bool = False,
) -> Path:
    return _check_no_symlinks_under(
        storage_root,
        ("tenants", str(tenant_id), "media", str(media_id), "source"),
        create_dirs=create_dirs,
    )


def _catalog_db_path(storage_root: Path, *, create_dirs: bool) -> Path:
    return _check_no_symlinks_under(
        storage_root,
        ("catalog", "media_library.sqlite3"),
        create_dirs=create_dirs,
    )


@contextmanager
def _open_catalog(storage_root: Path, *, create_if_missing: bool) -> Iterator[sqlite3.Connection | None]:
    db_path = _catalog_db_path(storage_root, create_dirs=create_if_missing)
    if not create_if_missing and not db_path.is_file():
        yield None
        return
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_items (
                tenant_id TEXT NOT NULL,
                media_id TEXT NOT NULL,
                category TEXT NOT NULL,
                filename TEXT NOT NULL,
                object_key TEXT NOT NULL,
                content_type TEXT NOT NULL,
                canonical_ext TEXT NOT NULL,
                container TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                duration_ms INTEGER,
                has_alpha INTEGER NOT NULL DEFAULT 0,
                video_codec TEXT,
                audio_codec TEXT,
                sample_rate INTEGER,
                channels INTEGER,
                tags_json TEXT NOT NULL,
                attestation_json TEXT NOT NULL,
                provenance_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ready',
                created_at TEXT NOT NULL,
                deleted_at TEXT,
                PRIMARY KEY (tenant_id, media_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_items_tenant_status "
            "ON media_items (tenant_id, status, category, created_at)"
        )
        yield conn
    finally:
        conn.close()


def _row_to_media_item(row: sqlite3.Row) -> MediaItem:
    att_raw = json.loads(row["attestation_json"])
    attestation = RightsAttestation(
        rights_attested=bool(att_raw["rights_attested"]),
        attested_by=str(att_raw["attested_by"]),
        attested_at=datetime.fromisoformat(str(att_raw["attested_at"])),
        license_basis=att_raw["license_basis"],
        attribution=att_raw.get("attribution"),
    )
    return MediaItem(
        media_id=uuid.UUID(str(row["media_id"])),
        tenant_id=uuid.UUID(str(row["tenant_id"])),
        category=row["category"],
        filename=str(row["filename"]),
        object_key=str(row["object_key"]),
        content_type=str(row["content_type"]),
        canonical_ext=str(row["canonical_ext"]),
        container=str(row["container"]),
        size_bytes=int(row["size_bytes"]),
        sha256=str(row["sha256"]),
        width=int(row["width"]) if row["width"] is not None else None,
        height=int(row["height"]) if row["height"] is not None else None,
        duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
        has_alpha=bool(row["has_alpha"]),
        video_codec=str(row["video_codec"]) if row["video_codec"] is not None else None,
        audio_codec=str(row["audio_codec"]) if row["audio_codec"] is not None else None,
        sample_rate=int(row["sample_rate"]) if row["sample_rate"] is not None else None,
        channels=int(row["channels"]) if row["channels"] is not None else None,
        tags=tuple(str(t) for t in json.loads(row["tags_json"])),
        attestation=attestation,
        provenance_json=json.loads(row["provenance_json"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
    )


def _ffprobe_isolated(path: Path, *, demuxer: str, timeout: int = PROBE_TIMEOUT_S) -> dict[str, Any]:
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("ffprobe is not installed")
    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-probesize",
        "50M",
        "-analyzeduration",
        "20M",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-f",
        demuxer,
        str(path),
    ]
    try:
        proc = run_bounded(
            cmd,
            timeout=timeout,
            env=_scrubbed_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaLibraryValidationError("media probe timed out") from exc
    except OutputLimitExceeded as exc:
        raise MediaLibraryValidationError("corrupt or unsupported media stream") from exc
    if proc.returncode != 0:
        raise MediaLibraryValidationError("corrupt or unsupported media stream")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MediaLibraryValidationError("unreadable media metadata") from exc


def _probe_image_or_logo(path: Path) -> _ProbedMedia:
    try:
        family = ingest.sniff_image(path)
    except ingest.UploadRejected as exc:
        raise MediaLibraryValidationError("file is not a valid PNG, JPEG, or WebP image") from exc

    expected_pil_fmt, content_type, canonical_ext = _IMAGE_FORMATS[family]
    try:
        with Image.open(path) as probe_img:
            width, height = probe_img.size
            actual_fmt = (probe_img.format or "").upper()
            if actual_fmt != expected_pil_fmt:
                raise MediaLibraryValidationError("image header does not match magic bytes")
            if not (1 <= width <= ingest.MAX_DIMENSION and 1 <= height <= ingest.MAX_DIMENSION):
                raise MediaLibraryValidationError(
                    f"image dimensions {width}x{height} are outside 1..{ingest.MAX_DIMENSION} pixels"
                )
            if width * height > MAX_IMAGE_PIXELS:
                raise MediaLibraryValidationError("image pixel count exceeds decompression-bomb limit")
            probe_img.verify()
        with Image.open(path) as decode_img:
            decode_img.load()
            has_alpha = decode_img.mode in ("RGBA", "LA") or (
                decode_img.mode == "P" and "transparency" in decode_img.info
            )
    except MediaLibraryValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        raise MediaLibraryValidationError("corrupt or unreadable image file") from exc

    return _ProbedMedia(
        content_type=content_type,
        canonical_ext=canonical_ext,
        container=family,
        width=width,
        height=height,
        duration_ms=None,
        has_alpha=has_alpha,
        video_codec=None,
        audio_codec=None,
        sample_rate=None,
        channels=None,
    )


def _probe_clip(path: Path, *, max_clip_seconds: int, display_filename: str) -> _ProbedMedia:
    try:
        family = ingest.sniff(path)
    except ingest.UploadRejected as exc:
        raise MediaLibraryValidationError("file is not a valid MP4, MOV, WebM, or MKV video clip") from exc

    demuxer = ingest.FAMILY_DEMUXERS[family]
    info = _ffprobe_isolated(path, demuxer=demuxer)
    fmt = info.get("format") or {}
    container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != demuxer:
        raise MediaLibraryValidationError("video container does not match magic bytes")

    streams = info.get("streams") or []
    video_streams = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not video_streams:
        raise MediaLibraryValidationError("video clip has no video track")
    v_stream = video_streams[0]
    v_codec = str(v_stream.get("codec_name") or "")
    if v_codec not in ingest.VIDEO_CODECS:
        raise MediaLibraryValidationError(f"unsupported video codec; use {ingest.VIDEO_CODEC_HINT}")

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
        raise MediaLibraryValidationError(
            f"video dimensions {width}x{height} are outside 16..{ingest.MAX_DIMENSION} pixels"
        )

    try:
        duration_ms = round(float(fmt.get("duration") or v_stream.get("duration")) * 1000)
    except (TypeError, ValueError) as exc:
        raise MediaLibraryValidationError("video clip has no readable duration") from exc
    if duration_ms < MIN_AV_DURATION_MS:
        raise MediaLibraryValidationError("video clip is shorter than 0.5 seconds")
    if duration_ms > max_clip_seconds * 1000:
        raise MediaLibraryQuotaError(
            f"clip duration {duration_ms / 1000:.1f}s exceeds plan limit of {max_clip_seconds}s",
            status_code=429,
        )

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    a_codec = str(audio_streams[0].get("codec_name")) if audio_streams and audio_streams[0].get("codec_name") else None

    hint_ext = Path(display_filename).suffix.lower()
    if container == "mov":
        if hint_ext == ".mov":
            content_type, canonical_ext = "video/quicktime", ".mov"
        else:
            content_type, canonical_ext = "video/mp4", ".mp4"
    else:
        if hint_ext == ".mkv":
            content_type, canonical_ext = "video/x-matroska", ".mkv"
        else:
            content_type, canonical_ext = "video/webm", ".webm"

    return _ProbedMedia(
        content_type=content_type,
        canonical_ext=canonical_ext,
        container=container,
        width=width,
        height=height,
        duration_ms=duration_ms,
        has_alpha=False,
        video_codec=v_codec,
        audio_codec=a_codec,
        sample_rate=None,
        channels=None,
    )


def _probe_music(path: Path, *, max_music_seconds: int) -> _ProbedMedia:
    try:
        family = ingest.sniff_audio(path)
    except ingest.UploadRejected as exc:
        raise MediaLibraryValidationError("file is not a valid WAV, MP3, M4A or native FLAC audio track") from exc

    demuxer = ingest.AUDIO_FAMILY_DEMUXERS[family]
    info = _ffprobe_isolated(path, demuxer=demuxer)
    fmt = info.get("format") or {}
    container = ingest.AUDIO_CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != demuxer:
        raise MediaLibraryValidationError("audio container does not match magic bytes")

    streams = info.get("streams") or []
    if any(s.get("codec_type") == "video" for s in streams):
        raise MediaLibraryValidationError("music upload must contain audio only with zero video streams")
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise MediaLibraryValidationError("music upload has no audio stream")

    a_stream = audio_streams[0]
    a_codec = str(a_stream.get("codec_name") or "")
    try:
        ingest.check_native_flac(container, streams, a_codec)
    except ingest.UploadRejected as exc:
        raise MediaLibraryValidationError(str(exc)) from exc
    if a_codec not in ingest.AUDIO_CODECS:
        raise MediaLibraryValidationError("unsupported audio codec; upload PCM WAV, MP3, AAC, ALAC or native FLAC")

    try:
        duration_ms = round(float(fmt.get("duration") or a_stream.get("duration")) * 1000)
    except (TypeError, ValueError) as exc:
        raise MediaLibraryValidationError("music track has no readable duration") from exc
    if duration_ms < MIN_AV_DURATION_MS:
        raise MediaLibraryValidationError("music track is shorter than 0.5 seconds")
    if duration_ms > max_music_seconds * 1000:
        raise MediaLibraryQuotaError(
            f"music duration {duration_ms / 1000:.1f}s exceeds plan limit of {max_music_seconds}s",
            status_code=429,
        )

    try:
        sample_rate = int(a_stream.get("sample_rate") or 0)
        channels = int(a_stream.get("channels") or 0)
    except ValueError as exc:
        raise MediaLibraryValidationError("unreadable audio stream sample rate or channel count") from exc
    if not (8000 <= sample_rate <= 192000 and 1 <= channels <= 8):
        raise MediaLibraryValidationError("unsupported audio sample rate or channel count")

    content_type, canonical_ext = _AUDIO_CONTENT_TYPES[container]
    return _ProbedMedia(
        content_type=content_type,
        canonical_ext=canonical_ext,
        container=container,
        width=None,
        height=None,
        duration_ms=duration_ms,
        has_alpha=False,
        video_codec=None,
        audio_codec=a_codec,
        sample_rate=sample_rate,
        channels=channels,
    )


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _write_part_stream(source: bytes | Path, part_path: Path, *, max_file_bytes: int) -> tuple[str, int]:
    part_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    if isinstance(source, bytes):
        total = len(source)
        if total <= 0:
            raise MediaLibraryValidationError("uploaded media file is empty")
        if total > max_file_bytes:
            raise MediaLibraryQuotaError(
                f"file size {total} bytes exceeds plan limit of {max_file_bytes} bytes",
                status_code=413,
            )
        digest.update(source)
        part_path.write_bytes(source)
        os.chmod(part_path, 0o644)
        return digest.hexdigest(), total

    src_path = Path(source)
    if not src_path.is_file():
        raise MediaLibraryValidationError("source upload file is missing")
    with src_path.open("rb") as reader, part_path.open("wb") as writer:
        for chunk in iter(lambda: reader.read(1 << 20), b""):
            total += len(chunk)
            if total > max_file_bytes:
                writer.close()
                part_path.unlink(missing_ok=True)
                raise MediaLibraryQuotaError(
                    f"file size exceeds plan limit of {max_file_bytes} bytes",
                    status_code=413,
                )
            digest.update(chunk)
            writer.write(chunk)
    if total <= 0:
        part_path.unlink(missing_ok=True)
        raise MediaLibraryValidationError("uploaded media file is empty")
    os.chmod(part_path, 0o644)
    return digest.hexdigest(), total


def _tenant_usage_snapshot(conn: sqlite3.Connection, tenant_id: uuid.UUID) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) AS held_bytes, COUNT(*) AS item_count "
        "FROM media_items WHERE tenant_id = ? AND status = 'ready'",
        (str(tenant_id),),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["held_bytes"]), int(row["item_count"])


def tenant_held_bytes(storage_root: Path, tenant_id: uuid.UUID | str) -> int:
    """Return total active library bytes currently stored for `tenant_id`."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            return 0
        held, _ = _tenant_usage_snapshot(conn, t_uuid)
        return held


def upload_library_media(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    category: MediaCategory,
    filename: str,
    data: bytes | Path,
    attestation: RightsAttestation,
    plan_name: str = "pro",
    tags: Sequence[str] | None = None,
    object_store: ObjectStore | None = None,
    plan_limit: MediaPlanLimit | None = None,
    media_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> MediaItem:
    """Validate, quota-gate, attest, store, and sync a tenant media item."""
    checked_att = validate_rights_attestation(attestation)
    if category not in MEDIA_CATEGORIES:
        raise MediaLibraryValidationError("unsupported media category")
    t_uuid = _parse_uuid_or_404(tenant_id)
    m_uuid = _parse_uuid_or_404(media_id) if media_id is not None else uuid.uuid4()
    limit = _resolve_plan_limit(plan_name, plan_limit)
    display_name = ingest.clean_filename(filename or category)
    clean_tags = _normalize_tags(tags)
    created_ts = now if now is not None else datetime.now(UTC)
    if created_ts.tzinfo is None or created_ts.utcoffset() is None:
        raise MediaLibraryValidationError("now must be timezone-aware")

    # Fast pre-probe quota check before decoding untrusted bytes.
    with _open_catalog(storage_root, create_if_missing=True) as conn:
        assert conn is not None
        held_bytes, item_count = _tenant_usage_snapshot(conn, t_uuid)
        if item_count >= limit.max_items:
            raise MediaLibraryQuotaError(
                f"tenant media library already holds {item_count} items (plan limit {limit.max_items})",
                status_code=429,
            )

    local_dest = _safe_media_source_path(storage_root, t_uuid, m_uuid, create_dirs=True)
    part_path = local_dest.parent / f".{uuid.uuid4().hex}.part"
    max_file_bytes = limit.max_bytes_for(category)

    try:
        sha256_hex, size_bytes = _write_part_stream(data, part_path, max_file_bytes=max_file_bytes)
        if held_bytes + size_bytes > limit.max_library_bytes:
            raise MediaLibraryQuotaError(
                f"tenant library storage limit exceeded ({held_bytes + size_bytes} > {limit.max_library_bytes} bytes)",
                status_code=429,
            )

        if category in ("image", "logo", "watermark"):
            probed = _probe_image_or_logo(part_path)
        elif category in ("clip", "transition", "intro", "outro"):
            probed = _probe_clip(part_path, max_clip_seconds=limit.max_clip_seconds, display_filename=display_name)
        elif category == "overlay":
            try:
                probed = _probe_image_or_logo(part_path)
            except MediaLibraryValidationError:
                probed = _probe_clip(part_path, max_clip_seconds=limit.max_clip_seconds, display_filename=display_name)
        else:
            probed = _probe_music(part_path, max_music_seconds=limit.max_music_seconds)

        obj_key = media_object_key(t_uuid, m_uuid)
        provenance = checked_att.to_provenance(m_uuid)
        prov_dict = provenance.model_dump(mode="json")

        if object_store is not None:
            object_store.put_file(obj_key, part_path, probed.content_type)

        try:
            with _open_catalog(storage_root, create_if_missing=True) as conn:
                assert conn is not None
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur_held, cur_count = _tenant_usage_snapshot(conn, t_uuid)
                    if cur_count >= limit.max_items:
                        raise MediaLibraryQuotaError(
                            f"tenant media library item limit ({limit.max_items}) reached",
                            status_code=429,
                        )
                    if cur_held + size_bytes > limit.max_library_bytes:
                        raise MediaLibraryQuotaError(
                            "tenant media library byte storage limit reached",
                            status_code=429,
                        )
                    part_path.replace(local_dest)
                    os.chmod(local_dest, 0o644)
                    conn.execute(
                        """
                        INSERT INTO media_items (
                            tenant_id, media_id, category, filename, object_key, content_type,
                            canonical_ext, container, size_bytes, sha256, width, height, duration_ms,
                            has_alpha, video_codec, audio_codec, sample_rate, channels,
                            tags_json, attestation_json, provenance_json, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?)
                        """,
                        (
                            str(t_uuid),
                            str(m_uuid),
                            category,
                            display_name,
                            obj_key,
                            probed.content_type,
                            probed.canonical_ext,
                            probed.container,
                            size_bytes,
                            sha256_hex,
                            probed.width,
                            probed.height,
                            probed.duration_ms,
                            1 if probed.has_alpha else 0,
                            probed.video_codec,
                            probed.audio_codec,
                            probed.sample_rate,
                            probed.channels,
                            json.dumps(list(clean_tags)),
                            json.dumps(checked_att.to_dict()),
                            json.dumps(prov_dict),
                            created_ts.isoformat(),
                        ),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        except Exception:
            if object_store is not None:
                object_store.delete_prefix(media_object_prefix(t_uuid, m_uuid))
            local_dest.unlink(missing_ok=True)
            raise
    finally:
        part_path.unlink(missing_ok=True)

    return MediaItem(
        media_id=m_uuid,
        tenant_id=t_uuid,
        category=category,
        filename=display_name,
        object_key=obj_key,
        content_type=probed.content_type,
        canonical_ext=probed.canonical_ext,
        container=probed.container,
        size_bytes=size_bytes,
        sha256=sha256_hex,
        width=probed.width,
        height=probed.height,
        duration_ms=probed.duration_ms,
        has_alpha=probed.has_alpha,
        video_codec=probed.video_codec,
        audio_codec=probed.audio_codec,
        sample_rate=probed.sample_rate,
        channels=probed.channels,
        tags=clean_tags,
        attestation=checked_att,
        provenance_json=prov_dict,
        created_at=created_ts,
    )


def get_media_item(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
) -> MediaItem:
    """Fetch a ready tenant media item; raises MediaLibraryNotFoundError (404) otherwise."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    m_uuid = _parse_uuid_or_404(media_id)
    _safe_media_source_path(storage_root, t_uuid, m_uuid, create_dirs=False)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            raise MediaLibraryNotFoundError("media item not found")
        row = conn.execute(
            "SELECT * FROM media_items WHERE tenant_id = ? AND media_id = ? AND status = 'ready'",
            (str(t_uuid), str(m_uuid)),
        ).fetchone()
        if row is None:
            raise MediaLibraryNotFoundError("media item not found")
        return _row_to_media_item(row)


def list_media_items(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    category: MediaCategory | None = None,
    tag: str | None = None,
    filename_contains: str | None = None,
) -> list[MediaItem]:
    """List ready media items owned by the tenant, optionally matching a literal filename substring."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    if category is not None and category not in MEDIA_CATEGORIES:
        raise MediaLibraryValidationError("unsupported media category")
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            return []
        query = "SELECT * FROM media_items WHERE tenant_id = ? AND status = 'ready'"
        params = [str(t_uuid)]
        if category is not None:
            query += " AND category = ?"
            params.append(category)
        if filename_contains is not None:
            # SQLite's built-in lower() handles only ASCII; project search also supports Unicode.
            conn.create_function("filename_lower", 1, str.lower, deterministic=True)
            query += " AND instr(filename_lower(filename), ?) > 0"
            params.append(filename_contains.lower())
        rows = conn.execute(query + " ORDER BY created_at DESC, media_id ASC", params)
        items = [_row_to_media_item(row) for row in rows]
    if tag is not None:
        normalized = _normalize_tags([tag])
        if not normalized:
            return []
        needle = normalized[0]
        items = [i for i in items if needle in i.tags]
    return items


def find_media_by_name(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    category: MediaCategory,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve one tenant-owned asset by category and optional name/tag, verifying integrity on disk (G86).

    Matches exact filename or stem (case-insensitive) first, then falls back to substring match,
    preferring the newest ready item. Returns ``(item, verified_local_path)`` or ``None``.
    """
    items = list_media_items(storage_root, tenant_id, category=category, tag=tag)
    if not items:
        return None

    chosen: MediaItem | None = None
    if name is not None and name.strip():
        needle = name.strip().lower()
        for item in items:
            if item.filename.lower() == needle or Path(item.filename).stem.lower() == needle:
                chosen = item
                break
        if chosen is None:
            for item in items:
                if needle in item.filename.lower():
                    chosen = item
                    break
    else:
        chosen = items[0]

    if chosen is None:
        return None
    verified_path = _ensure_verified_local_source(storage_root, chosen, object_store=object_store)
    return chosen, verified_path


def resolve_transition(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned custom transition asset by name or tag."""
    return find_media_by_name(
        storage_root, tenant_id, category="transition", name=name, tag=tag, object_store=object_store
    )


def resolve_overlay(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned custom overlay asset by name or tag."""
    return find_media_by_name(
        storage_root, tenant_id, category="overlay", name=name, tag=tag, object_store=object_store
    )


def resolve_sound_effect(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned custom sound effect asset by name or tag."""
    return find_media_by_name(
        storage_root, tenant_id, category="sound_effect", name=name, tag=tag, object_store=object_store
    )


def resolve_intro(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned channel intro clip by name or tag."""
    return find_media_by_name(storage_root, tenant_id, category="intro", name=name, tag=tag, object_store=object_store)


def resolve_outro(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned channel outro clip by name or tag."""
    return find_media_by_name(storage_root, tenant_id, category="outro", name=name, tag=tag, object_store=object_store)


def resolve_watermark(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    *,
    name: str | None = None,
    tag: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[MediaItem, Path] | None:
    """Resolve a tenant-owned watermark image asset by name or tag."""
    return find_media_by_name(
        storage_root, tenant_id, category="watermark", name=name, tag=tag, object_store=object_store
    )


def catalog_file_changes(storage_root: Path, tenant_id: uuid.UUID, media_ids: Sequence[uuid.UUID]):
    """Read names and last membership changes, including deletions, from one batch of catalog records."""
    if not media_ids:
        return
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            return
        for start in range(0, len(media_ids), 256):
            ids = [str(media_id) for media_id in media_ids[start : start + 256]]
            rows = conn.execute(
                "SELECT media_id, filename, status, coalesce(deleted_at, created_at) AS stamp "
                "FROM media_items WHERE tenant_id = ? AND media_id IN (SELECT value FROM json_each(?))",
                [str(tenant_id), json.dumps(ids)],
            )
            for row in rows:
                yield uuid.UUID(row["media_id"]), row["filename"], row["status"], datetime.fromisoformat(row["stamp"])


def delete_media_item(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
    *,
    object_store: ObjectStore | None = None,
) -> None:
    """Soft-delete catalog row, unlink local cached source, and purge ObjectStore prefix; 404 if absent."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    m_uuid = _parse_uuid_or_404(media_id)
    local_source = _safe_media_source_path(storage_root, t_uuid, m_uuid, create_dirs=False)

    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            raise MediaLibraryNotFoundError("media item not found")
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE media_items SET status = 'deleted', deleted_at = ? "
                "WHERE tenant_id = ? AND media_id = ? AND status = 'ready'",
                (datetime.now(UTC).isoformat(), str(t_uuid), str(m_uuid)),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise MediaLibraryNotFoundError("media item not found")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    if local_source.exists() and not local_source.is_symlink():
        local_source.unlink(missing_ok=True)
    if object_store is not None:
        object_store.delete_prefix(media_object_prefix(t_uuid, m_uuid))


def _ensure_verified_local_source(
    storage_root: Path,
    item: MediaItem,
    *,
    object_store: ObjectStore | None,
) -> Path:
    local_source = _safe_media_source_path(storage_root, item.tenant_id, item.media_id, create_dirs=True)
    if not local_source.exists():
        if object_store is None:
            raise MediaLibraryNotFoundError("media item source is missing")
        tmp_fetch = local_source.parent / f".{uuid.uuid4().hex}.fetch"
        try:
            try:
                object_store.get_file(item.object_key, tmp_fetch)
            except (FileNotFoundError, KeyError, OSError) as exc:
                raise MediaLibraryNotFoundError("media item source not found in object store") from exc
            if not tmp_fetch.is_file() or tmp_fetch.is_symlink():
                raise MediaLibraryNotFoundError("media item source not found in object store")
            fetched_sha, fetched_size = _sha256_file(tmp_fetch)
            if fetched_size != item.size_bytes or fetched_sha != item.sha256:
                raise MediaLibraryTamperError("fetched media item failed SHA-256 integrity check")
            os.chmod(tmp_fetch, 0o644)
            tmp_fetch.replace(local_source)
        finally:
            tmp_fetch.unlink(missing_ok=True)
        return local_source

    if local_source.is_symlink() or not local_source.is_file():
        raise MediaLibraryNotFoundError("media item not found")
    actual_sha, actual_size = _sha256_file(local_source)
    if actual_size != item.size_bytes or actual_sha != item.sha256:
        raise MediaLibraryTamperError("cached media item failed SHA-256 integrity check")
    return local_source


def _link_or_copy_verified(src: Path, dst: Path, *, expected_sha256: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        raise MediaLibraryNotFoundError("staged destination cannot be a symlink")
    if dst.is_file():
        existing_sha, _ = _sha256_file(dst)
        if existing_sha == expected_sha256:
            return
        dst.unlink()
    try:
        os.link(src, dst)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP):
            raise
    tmp_dst = dst.parent / f".{uuid.uuid4().hex}.stage"
    try:
        shutil.copyfile(src, tmp_dst)
        copied_sha, _ = _sha256_file(tmp_dst)
        if copied_sha != expected_sha256:
            raise MediaLibraryTamperError("staged copy failed SHA-256 verification")
        os.chmod(tmp_dst, 0o644)
        tmp_dst.replace(dst)
    finally:
        tmp_dst.unlink(missing_ok=True)


def stage_library_scene_asset(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
    job_dir: Path,
    start_ms: int,
    duration_ms: int,
    motion: Literal["none", "zoom_in", "zoom_out"] = "none",
    asset_id: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[Asset, VisualClip]:
    """Stage a library image, logo, or video clip into `<job_dir>/media/` as a canonical Timeline scene."""
    if start_ms < 0 or duration_ms <= 0:
        raise MediaLibraryValidationError("start_ms must be >= 0 and duration_ms must be > 0")
    item = get_media_item(storage_root, tenant_id, media_id)
    if item.category not in ("image", "logo", "clip"):
        raise MediaLibraryValidationError("music items cannot be staged as visual scene assets")

    verified_src = _ensure_verified_local_source(storage_root, item, object_store=object_store)
    rel_path = f"media/{item.media_id}{item.canonical_ext}"
    staged_dst = _check_no_symlinks_under(job_dir, ("media", f"{item.media_id}{item.canonical_ext}"), create_dirs=True)
    _link_or_copy_verified(verified_src, staged_dst, expected_sha256=item.sha256)

    resolved_id = asset_id or f"lib_{item.category}_{item.media_id.hex[:12]}"
    asset = Asset(
        id=resolved_id,
        kind="image" if item.category in ("image", "logo") else "video",
        path=rel_path,
        sha256=item.sha256,
        provenance=item.to_provenance(),
    )
    visual = VisualClip(
        asset_id=resolved_id,
        start_ms=start_ms,
        duration_ms=duration_ms,
        motion=motion,
    )
    return asset, visual


def stage_library_logo_overlay(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
    job_dir: Path,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    corner: LogoCorner = "top-right",
    max_logo_width_ratio: float = 0.24,
    margin_px: int = 48,
    opacity: float = 0.95,
    asset_id: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[EffectAsset, OverlayFx]:
    """Composite a tenant RGBA logo onto a transparent job-sized watermark canvas for `OverlayFx(blend='alpha')`."""
    if corner not in LOGO_CORNERS:
        raise MediaLibraryValidationError("unsupported logo corner")
    if canvas_width < 240 or canvas_height < 240 or canvas_width % 2 or canvas_height % 2:
        raise MediaLibraryValidationError("canvas_width and canvas_height must be even integers >= 240")
    if not (0.05 <= max_logo_width_ratio <= 0.8):
        raise MediaLibraryValidationError("max_logo_width_ratio must be in [0.05, 0.80]")
    if not (0.0 < opacity <= 1.0):
        raise MediaLibraryValidationError("opacity must be in (0.0, 1.0]")

    item = get_media_item(storage_root, tenant_id, media_id)
    if item.category not in ("logo", "image"):
        raise MediaLibraryValidationError("only logo or image items can be staged as a logo overlay")

    verified_src = _ensure_verified_local_source(storage_root, item, object_store=object_store)
    max_w = max(16, round(canvas_width * max_logo_width_ratio))
    max_h = max(16, round(canvas_height * max_logo_width_ratio))

    with Image.open(verified_src) as raw_img:
        logo_rgba = raw_img.convert("RGBA")

    src_w, src_h = logo_rgba.size
    if src_w > max_w or src_h > max_h:
        scale = min(max_w / src_w, max_h / src_h)
        new_w = max(1, round(src_w * scale))
        new_h = max(1, round(src_h * scale))
        logo_rgba = logo_rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

    logo_w, logo_h = logo_rgba.size
    safe_margin = max(0, min(margin_px, (canvas_width - logo_w) // 2, (canvas_height - logo_h) // 2))
    if corner == "top-left":
        x_pos, y_pos = safe_margin, safe_margin
    elif corner == "top-right":
        x_pos, y_pos = canvas_width - logo_w - safe_margin, safe_margin
    elif corner == "bottom-left":
        x_pos, y_pos = safe_margin, canvas_height - logo_h - safe_margin
    else:
        x_pos, y_pos = canvas_width - logo_w - safe_margin, canvas_height - logo_h - safe_margin

    canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    canvas.alpha_composite(logo_rgba, dest=(x_pos, y_pos))

    rel_name = f"{item.media_id}_logo_overlay.png"
    rel_path = f"effects/{rel_name}"
    out_png = _check_no_symlinks_under(job_dir, ("effects", rel_name), create_dirs=True)
    tmp_png = out_png.parent / f".{uuid.uuid4().hex}.overlay.png"
    try:
        canvas.save(tmp_png, format="PNG")
        os.chmod(tmp_png, 0o644)
        canvas_sha, _ = _sha256_file(tmp_png)
        tmp_png.replace(out_png)
    finally:
        tmp_png.unlink(missing_ok=True)

    resolved_id = asset_id or f"lib_logo_fx_{item.media_id.hex[:12]}"
    fx_asset = EffectAsset(
        id=resolved_id,
        kind="overlay",
        path=rel_path,
        sha256=canvas_sha,
        duration_ms=None,
        provenance=item.to_provenance(),
    )
    overlay_fx = OverlayFx(
        asset_id=resolved_id,
        blend="alpha",
        opacity=opacity,
        still=True,
    )
    return fx_asset, overlay_fx


def stage_library_music_bed(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
    job_dir: Path,
    offset_ms: int = 0,
    gain_db: float = -18.0,
    duck: bool = True,
    asset_id: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[EffectAsset, MusicFx]:
    """Stage a tenant library music track for sidechain-ducked background playback via `Effects.music`."""
    if offset_ms < 0:
        raise MediaLibraryValidationError("offset_ms must be >= 0")
    item = get_media_item(storage_root, tenant_id, media_id)
    if item.category != "music":
        raise MediaLibraryValidationError("only music items can be staged as a background music bed")

    verified_src = _ensure_verified_local_source(storage_root, item, object_store=object_store)
    rel_name = f"{item.media_id}{item.canonical_ext}"
    rel_path = f"effects/{rel_name}"
    staged_dst = _check_no_symlinks_under(job_dir, ("effects", rel_name), create_dirs=True)
    _link_or_copy_verified(verified_src, staged_dst, expected_sha256=item.sha256)

    resolved_id = asset_id or f"lib_music_fx_{item.media_id.hex[:12]}"
    fx_asset = EffectAsset(
        id=resolved_id,
        kind="music",
        path=rel_path,
        sha256=item.sha256,
        duration_ms=item.duration_ms,
        provenance=item.to_provenance(),
    )
    music_fx = MusicFx(
        asset_id=resolved_id,
        offset_ms=offset_ms,
        gain_db=gain_db,
        duck=duck,
    )
    return fx_asset, music_fx


def stage_library_music_audio_clip(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    media_id: uuid.UUID | str,
    job_dir: Path,
    start_ms: int = 0,
    duration_ms: int | None = None,
    gain_db: float = -18.0,
    asset_id: str | None = None,
    object_store: ObjectStore | None = None,
) -> tuple[Asset, AudioClip]:
    """Stage a tenant library music item directly as a Timeline `AudioClip`."""
    item = get_media_item(storage_root, tenant_id, media_id)
    if item.category != "music":
        raise MediaLibraryValidationError("only music items can be staged as music AudioClip")
    verified_src = _ensure_verified_local_source(storage_root, item, object_store=object_store)
    rel_name = f"{item.media_id}{item.canonical_ext}"
    rel_path = f"media/{rel_name}"
    staged_dst = _check_no_symlinks_under(job_dir, ("media", rel_name), create_dirs=True)
    _link_or_copy_verified(verified_src, staged_dst, expected_sha256=item.sha256)

    clip_dur = duration_ms if duration_ms is not None else (item.duration_ms or 1000)
    if start_ms < 0 or clip_dur <= 0:
        raise MediaLibraryValidationError("start_ms must be >= 0 and duration_ms must be > 0")
    resolved_id = asset_id or f"lib_music_{item.media_id.hex[:12]}"
    asset = Asset(
        id=resolved_id,
        kind="audio",
        path=rel_path,
        sha256=item.sha256,
        provenance=item.to_provenance(),
    )
    audio_clip = AudioClip(
        asset_id=resolved_id,
        start_ms=start_ms,
        duration_ms=clip_dur,
        gain_db=gain_db,
    )
    return asset, audio_clip


def render_job_with_library_media(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    job_dir: Path,
    scenes: Sequence[LibrarySceneSpec],
    narration_wav_path: Path | None = None,
    captions: Sequence[Caption] | None = None,
    logo_media_id: uuid.UUID | str | None = None,
    logo_corner: LogoCorner = "top-right",
    logo_opacity: float = 0.95,
    music_media_id: uuid.UUID | str | None = None,
    music_gain_db: float = -18.0,
    music_duck: bool = True,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    output_path: Path | None = None,
    object_store: ObjectStore | None = None,
    timeout_s: int = 300,
) -> JobMediaRenderResult:
    """Stage tenant library scenes, optional RGBA logo watermark & ducked music bed, and render verified MP4."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    if not scenes:
        raise MediaLibraryValidationError("at least one scene is required")

    job_dir.mkdir(parents=True, exist_ok=True)
    assets_by_id: dict[str, Asset] = {}
    items: list[Item] = []
    cursor_ms = 0

    for idx, scene in enumerate(scenes):
        if scene.duration_ms <= 0:
            raise MediaLibraryValidationError(f"scene {idx} duration_ms must be > 0")
        scene_asset, visual_clip = stage_library_scene_asset(
            storage_root,
            tenant_id=t_uuid,
            media_id=scene.media_id,
            job_dir=job_dir,
            start_ms=cursor_ms,
            duration_ms=scene.duration_ms,
            motion=scene.motion,
            object_store=object_store,
        )
        assets_by_id[scene_asset.id] = scene_asset
        items.append(visual_clip)
        cursor_ms += scene.duration_ms

    total_duration_ms = cursor_ms

    if narration_wav_path is not None:
        narr_src = Path(narration_wav_path)
        if not narr_src.is_file():
            raise MediaLibraryValidationError("narration_wav_path does not exist")
        narr_sha, _ = _sha256_file(narr_src)
        narr_dst = _check_no_symlinks_under(job_dir, ("media", "narration.wav"), create_dirs=True)
        _link_or_copy_verified(narr_src, narr_dst, expected_sha256=narr_sha)
        audio_info = _probe_music(narr_dst, max_music_seconds=3600)
        narr_dur = min(audio_info.duration_ms or total_duration_ms, total_duration_ms)
        narr_asset = Asset(
            id="narration_voice",
            kind="audio",
            path="media/narration.wav",
            sha256=narr_sha,
            provenance=Provenance(source="narration", license="customer-owned"),
        )
        assets_by_id[narr_asset.id] = narr_asset
        items.append(AudioClip(asset_id=narr_asset.id, start_ms=0, duration_ms=narr_dur, gain_db=0.0))

    if captions:
        for cap in captions:
            items.append(cap)

    fx_assets: list[EffectAsset] = []
    overlays: list[OverlayFx] = []
    music_fx: MusicFx | None = None

    if logo_media_id is not None:
        logo_fx_asset, overlay_fx = stage_library_logo_overlay(
            storage_root,
            tenant_id=t_uuid,
            media_id=logo_media_id,
            job_dir=job_dir,
            canvas_width=width,
            canvas_height=height,
            corner=logo_corner,
            opacity=logo_opacity,
            object_store=object_store,
        )
        fx_assets.append(logo_fx_asset)
        overlays.append(overlay_fx)

    if music_media_id is not None:
        music_fx_asset, music_fx = stage_library_music_bed(
            storage_root,
            tenant_id=t_uuid,
            media_id=music_media_id,
            job_dir=job_dir,
            offset_ms=0,
            gain_db=music_gain_db,
            duck=music_duck,
            object_store=object_store,
        )
        fx_assets.append(music_fx_asset)

    effects = (
        Effects(
            seed=f"tenant-media-{t_uuid}",
            assets=fx_assets,
            overlays=overlays,
            music=music_fx,
        )
        if fx_assets
        else None
    )

    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=total_duration_ms,
        assets=list(assets_by_id.values()),
        items=items,
        effects=effects,
    )

    timeline_path = job_dir / "timeline.json"
    timeline_path.write_text(json.dumps(tl.model_dump(mode="json"), indent=2) + "\n")
    os.chmod(timeline_path, 0o644)

    resolved_out = output_path if output_path is not None else (job_dir / "output.mp4")
    render(
        tl,
        asset_root=job_dir,
        work_dir=job_dir / "_work",
        out_path=resolved_out,
        timeout_s=timeout_s,
        effects_root=job_dir if effects is not None else None,
    )
    os.chmod(resolved_out, 0o644)
    summary = verify_output(resolved_out, tl, tolerance_ms=150)

    verify_path = job_dir / "verify.json"
    verify_path.write_text(json.dumps(summary, indent=2) + "\n")
    os.chmod(verify_path, 0o644)

    return JobMediaRenderResult(
        output_path=resolved_out,
        timeline_path=timeline_path,
        verify_path=verify_path,
        timeline=tl,
        verify_summary=summary,
    )


class TenantMediaLibrary:
    """Object-oriented facade binding a local storage root and optional ObjectStore backend."""

    def __init__(self, storage_root: Path, object_store: ObjectStore | None = None) -> None:
        self.storage_root = Path(storage_root)
        self.object_store = object_store

    def upload(
        self,
        *,
        tenant_id: uuid.UUID | str,
        category: MediaCategory,
        filename: str,
        data: bytes | Path,
        attestation: RightsAttestation,
        plan_name: str = "pro",
        tags: Sequence[str] | None = None,
        plan_limit: MediaPlanLimit | None = None,
        media_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> MediaItem:
        return upload_library_media(
            self.storage_root,
            tenant_id=tenant_id,
            category=category,
            filename=filename,
            data=data,
            attestation=attestation,
            plan_name=plan_name,
            tags=tags,
            object_store=self.object_store,
            plan_limit=plan_limit,
            media_id=media_id,
            now=now,
        )

    def get(self, tenant_id: uuid.UUID | str, media_id: uuid.UUID | str) -> MediaItem:
        return get_media_item(self.storage_root, tenant_id, media_id)

    def list(
        self,
        tenant_id: uuid.UUID | str,
        *,
        category: MediaCategory | None = None,
        tag: str | None = None,
    ) -> list[MediaItem]:
        return list_media_items(self.storage_root, tenant_id, category=category, tag=tag)

    def delete(self, tenant_id: uuid.UUID | str, media_id: uuid.UUID | str) -> None:
        delete_media_item(self.storage_root, tenant_id, media_id, object_store=self.object_store)

    def held_bytes(self, tenant_id: uuid.UUID | str) -> int:
        return tenant_held_bytes(self.storage_root, tenant_id)

    def presigned_download_url(
        self,
        tenant_id: uuid.UUID | str,
        media_id: uuid.UUID | str,
        ttl_s: int = 900,
    ) -> str:
        if self.object_store is None:
            raise MediaLibraryValidationError("object_store is not configured for presigned URLs")
        item = self.get(tenant_id, media_id)
        return self.object_store.presigned_get(item.object_key, ttl_s, item.filename)

    def stage_scene_asset(
        self,
        *,
        tenant_id: uuid.UUID | str,
        media_id: uuid.UUID | str,
        job_dir: Path,
        start_ms: int,
        duration_ms: int,
        motion: Literal["none", "zoom_in", "zoom_out"] = "none",
        asset_id: str | None = None,
    ) -> tuple[Asset, VisualClip]:
        return stage_library_scene_asset(
            self.storage_root,
            tenant_id=tenant_id,
            media_id=media_id,
            job_dir=job_dir,
            start_ms=start_ms,
            duration_ms=duration_ms,
            motion=motion,
            asset_id=asset_id,
            object_store=self.object_store,
        )

    def stage_logo_overlay(
        self,
        *,
        tenant_id: uuid.UUID | str,
        media_id: uuid.UUID | str,
        job_dir: Path,
        canvas_width: int = 1080,
        canvas_height: int = 1920,
        corner: LogoCorner = "top-right",
        max_logo_width_ratio: float = 0.24,
        margin_px: int = 48,
        opacity: float = 0.95,
        asset_id: str | None = None,
    ) -> tuple[EffectAsset, OverlayFx]:
        return stage_library_logo_overlay(
            self.storage_root,
            tenant_id=tenant_id,
            media_id=media_id,
            job_dir=job_dir,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            corner=corner,
            max_logo_width_ratio=max_logo_width_ratio,
            margin_px=margin_px,
            opacity=opacity,
            asset_id=asset_id,
            object_store=self.object_store,
        )

    def stage_music_bed(
        self,
        *,
        tenant_id: uuid.UUID | str,
        media_id: uuid.UUID | str,
        job_dir: Path,
        offset_ms: int = 0,
        gain_db: float = -18.0,
        duck: bool = True,
        asset_id: str | None = None,
    ) -> tuple[EffectAsset, MusicFx]:
        return stage_library_music_bed(
            self.storage_root,
            tenant_id=tenant_id,
            media_id=media_id,
            job_dir=job_dir,
            offset_ms=offset_ms,
            gain_db=gain_db,
            duck=duck,
            asset_id=asset_id,
            object_store=self.object_store,
        )

    def render_job(
        self,
        *,
        tenant_id: uuid.UUID | str,
        job_dir: Path,
        scenes: Sequence[LibrarySceneSpec],
        narration_wav_path: Path | None = None,
        captions: Sequence[Caption] | None = None,
        logo_media_id: uuid.UUID | str | None = None,
        logo_corner: LogoCorner = "top-right",
        logo_opacity: float = 0.95,
        music_media_id: uuid.UUID | str | None = None,
        music_gain_db: float = -18.0,
        music_duck: bool = True,
        width: int = 1080,
        height: int = 1920,
        fps: int = 30,
        output_path: Path | None = None,
        timeout_s: int = 300,
    ) -> JobMediaRenderResult:
        return render_job_with_library_media(
            self.storage_root,
            tenant_id=tenant_id,
            job_dir=job_dir,
            scenes=scenes,
            narration_wav_path=narration_wav_path,
            captions=captions,
            logo_media_id=logo_media_id,
            logo_corner=logo_corner,
            logo_opacity=logo_opacity,
            music_media_id=music_media_id,
            music_gain_db=music_gain_db,
            music_duck=music_duck,
            width=width,
            height=height,
            fps=fps,
            output_path=output_path,
            object_store=self.object_store,
            timeout_s=timeout_s,
        )
