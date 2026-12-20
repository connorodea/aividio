"""Standalone Ingest Transform API (`POST /v1/ingest/transforms`).

Transcodes uploaded or public-HTTPS-fetched media into durable normalized renditions:
- ``cfr_proxy``: constant-frame-rate H.264/AAC MP4 proxy (even dimensions, yuv420p, faststart)
- ``extract_audio``: uncompressed PCM WAV audio (optional loudness normalization)
- ``thumbnail``: single JPEG/PNG frame at timestamp ``at_s``
- ``contact_sheet``: tiled sprite sheet (``columns x rows``) with frame interval metadata

Every outbound URL fetch and redirect hop is guarded by ``netguard.py`` (HTTPS only, public IPs only,
connected directly to the checked IP to defeat DNS rebinding). Every produced rendition is registered
in the durable ``serve_assets`` table via ``serve_api.register_serve_asset``.
"""

from __future__ import annotations

import hashlib
import logging
import math
import subprocess
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import Upload, UploadStatus
from video_studio.ingest import (
    AUDIO_FAMILY_DEMUXERS,
    FAMILY_DEMUXERS,
    UploadRejected,
    clean_filename,
    ffprobe,
    is_audio,
    sniff,
    sniff_audio,
    source_path,
)
from video_studio.objectstore import from_settings, upload_key
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.render import RenderError, _ffmpeg
from video_studio.serve_api import ServeAssetOut, asset_to_out, register_serve_asset

router = APIRouter()
log = logging.getLogger(__name__)

MAX_REDIRECTS = 3
DEFAULT_MAX_FETCH_BYTES = 512 * 1024 * 1024  # 512 MiB
FETCH_TIMEOUT_S = 30.0
TRANSFORM_TIMEOUT_S = 180

# Tests may set an httpx.MockTransport here to test public fetch + redirect SSRF paths offline.
_fetch_transport: httpx.BaseTransport | None = None


class IngestSSRFError(ValueError):
    """Raised when an ingest URL or redirect hop violates SSRF rules (HTTP 422)."""


class IngestTransformError(RuntimeError):
    """Raised when media probing or ffmpeg transcoding fails."""


def validate_ingest_url(url: str) -> tuple[str, int, str]:
    """Validate `url` as a public HTTPS destination and return `(hostname, port, resolved_ip)`."""
    try:
        host, port = netguard.https_destination(url)
        ips = netguard.public_addresses(host, port)
    except ProviderError as exc:
        raise IngestSSRFError(str(exc)) from exc
    return host, port, ips[0]


def fetch_public_https_to_file(
    url: str,
    dest: Path,
    *,
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Download `url` to `dest` via netguard-pinned IP with per-hop redirect SSRF re-checking."""
    current = url
    active_transport = transport if transport is not None else _fetch_transport
    for hop in range(max_redirects + 1):
        host, port, ip = validate_ingest_url(current)
        parts = urlsplit(current)
        netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
        request = httpx.Request(
            "GET",
            target,
            headers={"Host": parts.netloc, "Accept-Encoding": "identity", "User-Agent": "VideoStudio-Ingest/1"},
            extensions={"sni_hostname": host, "timeout": httpx.Timeout(FETCH_TIMEOUT_S).as_dict()},
        )
        own_transport = active_transport is None
        tr = httpx.HTTPTransport(trust_env=False) if own_transport else active_transport
        assert tr is not None
        try:
            with closing(tr.handle_request(request)) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise IngestTransformError("redirect response missing Location header")
                    if hop >= max_redirects:
                        raise IngestSSRFError("ingest URL exceeded maximum redirect hops")
                    current = urljoin(current, location)
                    # Re-check redirect target immediately before next loop iteration.
                    validate_ingest_url(current)
                    continue
                if resp.status_code != 200:
                    raise IngestTransformError(f"source URL answered HTTP {resp.status_code}")
                cl = resp.headers.get("content-length")
                if cl is not None and cl.isascii() and cl.isdecimal() and int(cl) > max_bytes:
                    raise IngestTransformError(f"source file exceeds {max_bytes} byte limit")
                written = 0
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as fh:
                    for block in resp.iter_bytes(1 << 20):
                        written += len(block)
                        if written > max_bytes:
                            raise IngestTransformError(f"source file exceeds {max_bytes} byte limit")
                        fh.write(block)
                if written == 0:
                    raise IngestTransformError("source URL returned an empty body")
                return current
        finally:
            if own_transport:
                tr.close()
    raise IngestSSRFError("ingest URL exceeded maximum redirect hops")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CfrProxyTransform(_StrictModel):
    kind: Literal["cfr_proxy"] = "cfr_proxy"
    fps: int = Field(default=30, ge=1, le=120)
    width: int | None = Field(default=None, ge=64, le=4096)
    height: int | None = Field(default=None, ge=64, le=4096)
    max_width: int = Field(default=1280, ge=64, le=4096)
    max_height: int = Field(default=720, ge=64, le=4096)
    crf: int = Field(default=23, ge=14, le=35)
    preset: Literal["ultrafast", "veryfast", "fast", "medium"] = "veryfast"

    @model_validator(mode="after")
    def _even_explicit_dims(self) -> CfrProxyTransform:
        if self.width is not None and self.width % 2 != 0:
            raise ValueError("width must be an even integer")
        if self.height is not None and self.height % 2 != 0:
            raise ValueError("height must be an even integer")
        return self


class ExtractAudioTransform(_StrictModel):
    kind: Literal["extract_audio"] = "extract_audio"
    sample_rate: Literal[16000, 22050, 44100, 48000] = 48000
    channels: Literal[1, 2] = 2
    normalize_lufs: float | None = Field(default=None, ge=-30.0, le=-5.0)


class ThumbnailTransform(_StrictModel):
    kind: Literal["thumbnail"] = "thumbnail"
    at_s: float = Field(default=0.0, ge=0.0)
    width: int | None = Field(default=None, ge=32, le=4096)
    format: Literal["jpg", "png"] = "jpg"


class ContactSheetTransform(_StrictModel):
    kind: Literal["contact_sheet"] = "contact_sheet"
    columns: int = Field(default=4, ge=1, le=10)
    rows: int = Field(default=3, ge=1, le=10)
    tile_width: int = Field(default=320, ge=64, le=640)
    format: Literal["jpg", "png"] = "jpg"


TransformSpec = Annotated[
    CfrProxyTransform | ExtractAudioTransform | ThumbnailTransform | ContactSheetTransform,
    Field(discriminator="kind"),
]


class IngestTransformRequest(_StrictModel):
    upload_id: uuid.UUID | None = None
    url: str | None = Field(default=None, min_length=8, max_length=2048)
    filename: str | None = Field(default=None, min_length=1, max_length=200)
    transforms: list[TransformSpec] = Field(min_length=1, max_length=8)
    retention_ttl_s: int | None = Field(default=None, ge=60, le=365 * 86400)

    @model_validator(mode="after")
    def _one_source(self) -> IngestTransformRequest:
        if (self.upload_id is None) == (self.url is None):
            raise ValueError("provide exactly one of upload_id or url")
        return self


class IngestSourceSummary(BaseModel):
    upload_id: uuid.UUID | None
    filename: str
    size_bytes: int
    sha256: str
    duration_ms: int | None
    width: int | None
    height: int | None
    video_codec: str | None
    audio_codec: str | None
    has_video: bool
    has_audio: bool


class IngestTransformOut(BaseModel):
    source: IngestSourceSummary
    assets: list[ServeAssetOut]


def _run_ffmpeg(cmd: list[str], *, timeout_s: int = TRANSFORM_TIMEOUT_S) -> None:
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise IngestTransformError(f"ffmpeg timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise IngestTransformError(f"ffmpeg output exceeded {exc.limit_bytes} byte limit") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace")[-1200:]
        raise IngestTransformError(stderr or "ffmpeg transform failed")


def _probe_local_source(path: Path, filename: str) -> dict[str, Any]:
    demuxer: str | None = None
    try:
        if is_audio(filename):
            demuxer = AUDIO_FAMILY_DEMUXERS[sniff_audio(path)]
        else:
            demuxer = FAMILY_DEMUXERS[sniff(path)]
    except UploadRejected:
        # Try audio sniff fallback if URL had no clear extension
        try:
            demuxer = AUDIO_FAMILY_DEMUXERS[sniff_audio(path)]
        except UploadRejected as exc:
            raise IngestTransformError(str(exc)) from exc

    try:
        info = ffprobe(path, demuxer=demuxer)
    except UploadRejected as exc:
        raise IngestTransformError(str(exc)) from exc

    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    v_streams = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    dur_raw = fmt.get("duration") or (v_streams[0].get("duration") if v_streams else None)
    if dur_raw is None and a_streams:
        dur_raw = a_streams[0].get("duration")
    duration_ms: int | None = None
    try:
        if dur_raw not in (None, "", "N/A"):
            duration_ms = max(0, round(float(dur_raw) * 1000))
    except (TypeError, ValueError):
        duration_ms = None

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)

    return {
        "demuxer": demuxer,
        "size_bytes": path.stat().st_size,
        "sha256": h.hexdigest(),
        "duration_ms": duration_ms,
        "width": int(v_streams[0].get("width") or 0) or None if v_streams else None,
        "height": int(v_streams[0].get("height") or 0) or None if v_streams else None,
        "video_codec": v_streams[0].get("codec_name") if v_streams else None,
        "audio_codec": a_streams[0].get("codec_name") if a_streams else None,
        "has_video": bool(v_streams),
        "has_audio": bool(a_streams),
    }


def transcode_cfr_proxy(
    src_path: Path,
    out_path: Path,
    spec: CfrProxyTransform,
    *,
    demuxer: str | None = None,
    has_audio: bool = True,
    timeout_s: int = TRANSFORM_TIMEOUT_S,
) -> dict[str, Any]:
    """Transcode `src_path` to a normalized constant-frame-rate H.264/AAC MP4 proxy."""
    if spec.width is not None and spec.height is not None:
        scale = (
            f"scale={spec.width}:{spec.height}:force_original_aspect_ratio=decrease,"
            f"pad={spec.width}:{spec.height}:(ow-iw)/2:(oh-ih)/2:black"
        )
    else:
        scale = (
            f"scale='min({spec.max_width},iw)':'min({spec.max_height},ih)'"
            ":force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2"
        )
    vf = f"fps={spec.fps},{scale},format=yuv420p"
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        *(["-f", demuxer] if demuxer else []),
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        *(["-map", "0:a:0?"] if has_audio else ["-an"]),
        "-vf",
        vf,
        "-fps_mode",
        "cfr",
        "-r",
        str(spec.fps),
        "-c:v",
        "libx264",
        "-preset",
        spec.preset,
        "-crf",
        str(spec.crf),
        "-pix_fmt",
        "yuv420p",
        *(["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k"] if has_audio else []),
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    return {
        "transform": "cfr_proxy",
        "target_fps": spec.fps,
        "crf": spec.crf,
        "preset": spec.preset,
    }


def extract_wav_audio(
    src_path: Path,
    out_path: Path,
    spec: ExtractAudioTransform,
    *,
    demuxer: str | None = None,
    timeout_s: int = TRANSFORM_TIMEOUT_S,
) -> dict[str, Any]:
    """Extract normalized PCM WAV audio from `src_path`."""
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        *(["-f", demuxer] if demuxer else []),
        "-i",
        str(src_path),
        "-vn",
        "-map",
        "0:a:0",
        *(["-af", f"loudnorm=I={spec.normalize_lufs}:TP=-1.5:LRA=11"] if spec.normalize_lufs is not None else []),
        "-ar",
        str(spec.sample_rate),
        "-ac",
        str(spec.channels),
        "-c:a",
        "pcm_s16le",
        str(out_path),
    ]
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    return {
        "transform": "extract_audio",
        "sample_rate": spec.sample_rate,
        "channels": spec.channels,
        "normalize_lufs": spec.normalize_lufs,
    }


def generate_thumbnail(
    src_path: Path,
    out_path: Path,
    spec: ThumbnailTransform,
    *,
    duration_ms: int | None = None,
    demuxer: str | None = None,
    timeout_s: int = TRANSFORM_TIMEOUT_S,
) -> dict[str, Any]:
    """Extract one JPEG or PNG thumbnail frame from `src_path`."""
    ts = spec.at_s
    if duration_ms is not None and duration_ms > 0:
        max_ts = max(0.0, (duration_ms / 1000.0) - 0.05)
        ts = min(ts, max_ts)
    vf_parts: list[str] = []
    if spec.width is not None:
        vf_parts.append(f"scale={spec.width}:-2")
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        "-ss",
        f"{ts:.3f}",
        *(["-f", demuxer] if demuxer else []),
        "-i",
        str(src_path),
        "-frames:v",
        "1",
        *(["-vf", ",".join(vf_parts)] if vf_parts else []),
        *(["-q:v", "3"] if spec.format == "jpg" else []),
        str(out_path),
    ]
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    return {"transform": "thumbnail", "at_s": round(ts, 3), "format": spec.format}


def generate_contact_sheet(
    src_path: Path,
    out_path: Path,
    spec: ContactSheetTransform,
    *,
    duration_ms: int | None = None,
    demuxer: str | None = None,
    timeout_s: int = TRANSFORM_TIMEOUT_S,
) -> dict[str, Any]:
    """Generate a tiled contact-sheet sprite sheet (`columns x rows`) from `src_path`."""
    total_frames = spec.columns * spec.rows
    duration_s = max(0.2, (duration_ms or 1000) / 1000.0)
    sample_fps = max(0.05, total_frames / duration_s)
    interval_s = round(duration_s / total_frames, 3)
    vf = f"fps={sample_fps:.6f},scale={spec.tile_width}:-2,tile={spec.columns}x{spec.rows}"
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        *(["-f", demuxer] if demuxer else []),
        "-i",
        str(src_path),
        "-vf",
        vf,
        "-frames:v",
        "1",
        *(["-q:v", "3"] if spec.format == "jpg" else []),
        str(out_path),
    ]
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    timestamps_s = [round(min(duration_s, (i + 0.5) * (duration_s / total_frames)), 3) for i in range(total_frames)]
    return {
        "transform": "contact_sheet",
        "columns": spec.columns,
        "rows": spec.rows,
        "tile_width": spec.tile_width,
        "frame_count": total_frames,
        "interval_s": interval_s,
        "timestamps_s": timestamps_s,
        "format": spec.format,
    }


def run_transforms_on_file(
    src_path: Path,
    filename: str,
    transforms: list[TransformSpec],
    out_dir: Path,
    *,
    timeout_s: int = TRANSFORM_TIMEOUT_S,
) -> tuple[dict[str, Any], list[tuple[Path, str, str, str, dict[str, Any]]]]:
    """Run all requested transforms on local file `src_path`.

    Returns `(source_info, outputs)` where each output is `(file_path, filename, content_type, kind, meta)`.
    """
    info = _probe_local_source(src_path, filename)
    stem = Path(clean_filename(filename)).stem or "source"
    demuxer = info["demuxer"]
    outputs: list[tuple[Path, str, str, str, dict[str, Any]]] = []
    out_dir.mkdir(parents=True, exist_ok=True)

    for idx, spec in enumerate(transforms):
        suffix_idx = f"_{idx}" if len(transforms) > 1 else ""
        if isinstance(spec, CfrProxyTransform):
            if not info["has_video"]:
                raise IngestTransformError("cfr_proxy requires a video stream")
            out_name = f"{stem}_proxy{suffix_idx}.mp4"
            out_file = out_dir / out_name
            meta = transcode_cfr_proxy(
                src_path,
                out_file,
                spec,
                demuxer=demuxer,
                has_audio=info["has_audio"],
                timeout_s=timeout_s,
            )
            outputs.append((out_file, out_name, "video/mp4", "cfr_proxy", meta))
        elif isinstance(spec, ExtractAudioTransform):
            if not info["has_audio"]:
                raise IngestTransformError("extract_audio requires an audio stream")
            out_name = f"{stem}_audio{suffix_idx}.wav"
            out_file = out_dir / out_name
            meta = extract_wav_audio(src_path, out_file, spec, demuxer=demuxer, timeout_s=timeout_s)
            outputs.append((out_file, out_name, "audio/wav", "audio", meta))
        elif isinstance(spec, ThumbnailTransform):
            if not info["has_video"]:
                raise IngestTransformError("thumbnail requires a video stream")
            ext = spec.format
            ct = "image/jpeg" if ext == "jpg" else "image/png"
            out_name = f"{stem}_thumb{suffix_idx}.{ext}"
            out_file = out_dir / out_name
            meta = generate_thumbnail(
                src_path,
                out_file,
                spec,
                duration_ms=info["duration_ms"],
                demuxer=demuxer,
                timeout_s=timeout_s,
            )
            outputs.append((out_file, out_name, ct, "thumbnail", meta))
        elif isinstance(spec, ContactSheetTransform):
            if not info["has_video"]:
                raise IngestTransformError("contact_sheet requires a video stream")
            ext = spec.format
            ct = "image/jpeg" if ext == "jpg" else "image/png"
            out_name = f"{stem}_sprite{suffix_idx}.{ext}"
            out_file = out_dir / out_name
            meta = generate_contact_sheet(
                src_path,
                out_file,
                spec,
                duration_ms=info["duration_ms"],
                demuxer=demuxer,
                timeout_s=timeout_s,
            )
            outputs.append((out_file, out_name, ct, "contact_sheet", meta))

    return info, outputs


@router.post("/v1/ingest/transforms", status_code=status.HTTP_201_CREATED, response_model=IngestTransformOut)
def create_ingest_transform(
    body: IngestTransformRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> IngestTransformOut:
    """Transcode an uploaded or public-HTTPS source into normalized CFR proxies, WAV audio, thumbnails, or sprites."""
    settings = get_settings()
    source_upload_id: uuid.UUID | None = None

    with tempfile.TemporaryDirectory(prefix="ingest-transform-") as tmp:
        tmp_dir = Path(tmp)
        if body.upload_id is not None:
            upload = db.get(Upload, body.upload_id)
            if (
                upload is None
                or upload.tenant_id != tenant_id
                or upload.status != UploadStatus.READY
                or upload.deleted_at is not None
            ):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
            source_upload_id = upload.id
            src_name = clean_filename(body.filename or upload.filename)
            local_src = source_path(settings.data_dir, tenant_id, upload.id)
            if not local_src.is_file() and settings.storage_backend == "s3":
                fetched = tmp_dir / "source_from_s3"
                from_settings(settings).get_file(upload_key(tenant_id, upload.id), fetched)
                local_src = fetched
            if not local_src.is_file():
                raise HTTPException(status.HTTP_404_NOT_FOUND, "upload source file not found")
        else:
            assert body.url is not None
            try:
                validate_ingest_url(body.url)
            except IngestSSRFError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
            url_name = urlsplit(body.url).path.rstrip("/").rsplit("/", 1)[-1] or "source.mp4"
            src_name = clean_filename(body.filename or url_name)
            local_src = tmp_dir / "downloaded_source"
            try:
                fetch_public_https_to_file(body.url, local_src)
            except IngestSSRFError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
            except IngestTransformError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

        try:
            source_info, outputs = run_transforms_on_file(
                local_src,
                src_name,
                body.transforms,
                tmp_dir / "outputs",
                timeout_s=min(settings.render_timeout_s, math.ceil(TRANSFORM_TIMEOUT_S)),
            )
        except (IngestTransformError, RenderError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

        registered: list[ServeAssetOut] = []
        for out_path, out_name, content_type, kind, meta in outputs:
            row = register_serve_asset(
                db,
                settings,
                tenant_id=tenant_id,
                source_path=out_path,
                filename=out_name,
                content_type=content_type,
                kind=kind,
                upload_id=source_upload_id,
                retention_ttl_s=body.retention_ttl_s,
                meta=meta,
            )
            registered.append(asset_to_out(row, settings))
        db.commit()

    return IngestTransformOut(
        source=IngestSourceSummary(
            upload_id=source_upload_id,
            filename=src_name,
            size_bytes=source_info["size_bytes"],
            sha256=source_info["sha256"],
            duration_ms=source_info["duration_ms"],
            width=source_info["width"],
            height=source_info["height"],
            video_codec=source_info["video_codec"],
            audio_codec=source_info["audio_codec"],
            has_video=source_info["has_video"],
            has_audio=source_info["has_audio"],
        ),
        assets=registered,
    )
