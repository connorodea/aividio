"""Auto B-roll compositor for uploaded talking-head footage (VS-08-003).

Plans B-roll slots from transcript words (0-100% frequency slider) and/or manual per-insert specs,
normalizes user-facing layouts (`cover`, `split-50` / `split_50_50`, `pip` / `pip-br`, `pip-tr`,
`split-35`, `rounded`), resolves clips across explicit tenant uploads -> tenant asset library ->
stock media -> offline procedural B-roll, writes a canonical `Timeline` with 100% asset provenance,
enforces 404 tenant isolation and symlink confinement, and composites the final 1080x1920@30fps MP4
via process-isolated FFmpeg while keeping the talking-head audio track untouched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from PIL import Image, ImageDraw, ImageFont

from video_studio import asset_library, broll, ingest
from video_studio.db import Job, Upload, UploadStatus
from video_studio.edit_ops import Word
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import MediaResult
from video_studio.render import (
    BT709,
    BT709_OUT,
    FONT_PATH,
    CaptionImage,
    RenderError,
    render_caption_png,
    verify_output,
)
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    Provenance,
    Timeline,
    VisualClip,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

BrollLayout = broll.Layout
UserBrollLayout = Literal[
    "cover",
    "full",
    "split",
    "split_50_50",
    "split-50",
    "split-35",
    "pip",
    "pip-br",
    "pip-tr",
    "rounded",
]

LAYOUT_ALIASES: Final[dict[str, BrollLayout]] = broll.LAYOUT_ALIASES


def layout_catalog() -> list[dict[str, object]]:
    """Structured catalog of canonical B-roll layouts and their accepted user-facing aliases."""
    aliases_by_canonical: dict[str, list[str]] = {layout: [] for layout in broll.LAYOUTS}
    for alias, canonical in broll.LAYOUT_ALIASES.items():
        if alias != canonical:
            aliases_by_canonical[canonical].append(alias)

    descriptions: dict[str, str] = {
        "full": "Full-frame cover cutaway filling 100% of the canvas while preserving talking-head audio.",
        "rounded": "Centered rounded cutaway card (86% width x 50% height) over the talking-head frame.",
        "split-50": "50/50 vertical split screen: B-roll on the top half, reframed talking head on the bottom half.",
        "split-35": "35/65 vertical split screen: B-roll on the top 35%, reframed talking head below.",
        "pip-br": "Picture-in-picture inset (40% width x 22% height) anchored bottom-right over the talking head.",
        "pip-tr": "Picture-in-picture inset (40% width x 22% height) anchored top-right over the talking head.",
    }
    return [
        {
            "id": layout,
            "aliases": sorted(aliases_by_canonical[layout]),
            "description": descriptions[layout],
        }
        for layout in broll.LAYOUTS
    ]


_SAFE_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_CAPTION_STYLE: Final[CaptionStyle] = CaptionStyle(y_ratio=0.88)
_WORD_HIGHLIGHT_RGBA: Final[tuple[int, int, int, int]] = (255, 214, 10, 255)


class BrollCompositorError(RuntimeError):
    """Base error raised by the uploaded-footage B-roll compositor."""


class BrollValidationError(ValueError):
    """Invalid B-roll configuration or media validation error."""


class BrollResourceNotFoundError(BrollCompositorError):
    """Tenant isolation or path confinement failure (always HTTP 404, never 403)."""

    status_code: int = 404

    def __init__(self, message: str = "resource not found") -> None:
        super().__init__(message)
        self.status_code = 404


@dataclass(frozen=True)
class BrollInsertSpec:
    start_ms: int
    end_ms: int
    query: str
    layout: str = "cover"
    asset_upload_id: uuid.UUID | str | None = None


@dataclass(frozen=True)
class PlannedBrollInsert:
    start_ms: int
    end_ms: int
    query: str
    layout: BrollLayout
    requested_layout: str
    source_mode: Literal["auto", "manual"]
    asset_upload_id: str | None = None

    def to_broll_slot(self, path: str | None = None) -> broll.BrollSlot:
        return broll.BrollSlot(
            start_ms=self.start_ms,
            end_ms=self.end_ms,
            query=self.query,
            layout=self.layout,
            path=path,
        )


@dataclass(frozen=True)
class ResolvedBrollInsert:
    index: int
    start_ms: int
    end_ms: int
    query: str
    layout: BrollLayout
    requested_layout: str
    source_mode: Literal["auto", "manual"]
    asset_id: str
    clip_path: Path
    rel_path: str
    container: str
    sha256: str
    provenance: Provenance

    def to_broll_slot(self) -> broll.BrollSlot:
        return broll.BrollSlot(
            start_ms=self.start_ms,
            end_ms=self.end_ms,
            query=self.query,
            layout=self.layout,
            path=str(self.clip_path),
        )

    def to_manifest_entry(self) -> dict:
        return {
            "index": self.index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.end_ms - self.start_ms,
            "query": self.query,
            "layout": self.layout,
            "requested_layout": self.requested_layout,
            "source_mode": self.source_mode,
            "asset_id": self.asset_id,
            "path": self.rel_path,
            "container": self.container,
            "sha256": self.sha256,
            "provenance": self.provenance.model_dump(exclude_none=True),
        }


@dataclass(frozen=True)
class TenantBrollJobContext:
    tenant_id: uuid.UUID
    job_id: uuid.UUID
    upload_id: uuid.UUID
    job_dir: Path
    source_path: Path
    source_info: ingest.MediaInfo
    source_sha256: str


@dataclass(frozen=True)
class BrollRenderResult:
    job_id: uuid.UUID
    tenant_id: uuid.UUID
    output_path: Path
    timeline_path: Path
    manifest_path: Path
    verify_path: Path
    timeline: Timeline
    inserts: list[ResolvedBrollInsert]
    verification: dict


def _scrubbed_env() -> dict[str, str]:
    """Minimal environment passed to ffmpeg/ffprobe child processes."""
    return {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}


def _run_isolated(cmd: list[str], *, timeout_s: int = 120) -> subprocess.CompletedProcess[bytes]:
    """Run an external media binary via `run_bounded` with scrubbed env, DEVNULL stdin, and process-group reaping."""
    try:
        proc = run_bounded(cmd, timeout=float(timeout_s), env=_scrubbed_env())
    except subprocess.TimeoutExpired as exc:
        raise BrollCompositorError(f"media process timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise BrollCompositorError(f"media process {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace")[-2000:]
        raise BrollCompositorError(f"media command failed ({proc.returncode}): {detail}")
    return proc


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _stage_immutable_file(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if _sha256_file(dest) == _sha256_file(src):
            return dest
        tmp_copy = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copyfile(src, tmp_copy)
            os.replace(tmp_copy, dest)
        finally:
            tmp_copy.unlink(missing_ok=True)
        return dest
    tmp_link = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        try:
            os.link(src, tmp_link)
        except OSError:
            shutil.copyfile(src, tmp_link)
        os.replace(tmp_link, dest)
    finally:
        tmp_link.unlink(missing_ok=True)
    return dest


def normalize_broll_layout(layout: str) -> BrollLayout:
    """Normalize user-facing layout names (`cover`, `split_50_50`, `pip`, etc.) to `broll.Layout`."""
    return broll.normalize_layout(layout)


def plan_broll_inserts(
    words: Sequence[Word],
    total_ms: int,
    frequency: int = 40,
    *,
    default_layout: str = "cover",
    layout_cycle: Sequence[str] | None = None,
    slot_ms: int = 2400,
    manual_inserts: Sequence[BrollInsertSpec | dict] | None = None,
) -> list[PlannedBrollInsert]:
    """Plan automatic (`0..100%`) and/or manual B-roll inserts with per-slot canonical layouts."""
    if isinstance(frequency, bool) or not isinstance(frequency, int) or not 0 <= frequency <= 100:
        raise ValueError("frequency must be an integer in 0..100")
    if isinstance(total_ms, bool) or total_ms <= 0:
        raise ValueError("total_ms must be positive")

    norm_default = normalize_broll_layout(default_layout)
    raw_default = default_layout.strip()

    norm_cycle: list[tuple[BrollLayout, str]] | None = None
    if layout_cycle is not None:
        if len(layout_cycle) == 0:
            raise ValueError("layout_cycle must contain at least one layout when provided")
        norm_cycle = [(normalize_broll_layout(item), str(item).strip()) for item in layout_cycle]

    auto_raw = broll.plan_broll(
        words,
        total_ms=total_ms,
        frequency=frequency,
        layout=norm_default,
        slot_ms=slot_ms,
    )
    auto_meta: dict[tuple[int, int], tuple[BrollLayout, str]] = {}
    auto_slots: list[broll.BrollSlot] = []
    for idx, slot in enumerate(auto_raw):
        if norm_cycle is not None:
            chosen_layout, req_layout = norm_cycle[idx % len(norm_cycle)]
            slot = replace(slot, layout=chosen_layout)
        else:
            chosen_layout, req_layout = norm_default, raw_default
        auto_slots.append(slot)
        auto_meta[(slot.start_ms, slot.end_ms)] = (chosen_layout, req_layout)

    manual_dicts: list[dict] = []
    manual_meta: dict[tuple[int, int], tuple[BrollLayout, str, str | None]] = {}
    for item in manual_inserts or ():
        if isinstance(item, BrollInsertSpec):
            start_ms = int(item.start_ms)
            end_ms = int(item.end_ms)
            query = item.query
            raw_layout = item.layout or default_layout
            raw_uid = item.asset_upload_id
        elif isinstance(item, Mapping):
            start_ms = int(item["start_ms"])
            end_ms = int(item["end_ms"])
            query = str(item.get("query", ""))
            raw_layout = str(item.get("layout") or default_layout)
            raw_uid = item.get("asset_upload_id")
        else:
            raise ValueError("manual_inserts entries must be BrollInsertSpec or dict")

        norm_layout = normalize_broll_layout(raw_layout)
        uid_str = str(raw_uid).strip() if raw_uid is not None else None
        manual_dicts.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "query": query,
                "layout": norm_layout,
            }
        )
        manual_meta[(start_ms, end_ms)] = (norm_layout, str(raw_layout).strip(), uid_str)

    m_slots = broll.manual_slots(manual_dicts, total_ms=total_ms, default_layout=norm_default) if manual_dicts else []
    merged = broll.merge_manual(auto_slots, m_slots) if m_slots else auto_slots

    planned: list[PlannedBrollInsert] = []
    for slot in merged:
        key = (slot.start_ms, slot.end_ms)
        if key in manual_meta:
            m_layout, req_layout, uid_str = manual_meta[key]
            planned.append(
                PlannedBrollInsert(
                    start_ms=slot.start_ms,
                    end_ms=slot.end_ms,
                    query=slot.query,
                    layout=m_layout,
                    requested_layout=req_layout,
                    source_mode="manual",
                    asset_upload_id=uid_str,
                )
            )
        else:
            a_layout, req_layout = auto_meta[key]
            planned.append(
                PlannedBrollInsert(
                    start_ms=slot.start_ms,
                    end_ms=slot.end_ms,
                    query=slot.query,
                    layout=a_layout,
                    requested_layout=req_layout,
                    source_mode="auto",
                    asset_upload_id=None,
                )
            )
    return planned


def _parse_uuid_or_404(raw: uuid.UUID | str | None) -> uuid.UUID:
    if raw is None:
        raise BrollResourceNotFoundError("resource not found")
    if isinstance(raw, uuid.UUID):
        return raw
    if not isinstance(raw, str):
        raise BrollResourceNotFoundError("resource not found")
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise BrollResourceNotFoundError("resource not found")
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError as exc:
        raise BrollResourceNotFoundError("resource not found") from exc
    if str(parsed) != cleaned.lower():
        raise BrollResourceNotFoundError("resource not found")
    return parsed


def _ensure_confined_no_symlinks(
    target: Path,
    storage_root: Path,
    *,
    allow_missing_leaf: bool = False,
) -> Path:
    if storage_root.is_symlink():
        raise BrollResourceNotFoundError("resource not found")
    root_real = storage_root.resolve()
    try:
        rel = target.relative_to(storage_root)
    except ValueError as exc:
        raise BrollResourceNotFoundError("resource not found") from exc

    cur = storage_root
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise BrollResourceNotFoundError("resource not found")
        cur = cur / part
        if cur.is_symlink():
            raise BrollResourceNotFoundError("resource not found")

    if not allow_missing_leaf and not target.exists():
        raise BrollResourceNotFoundError("resource not found")

    resolved = target.resolve()
    if not resolved.is_relative_to(root_real):
        raise BrollResourceNotFoundError("resource not found")
    return resolved


def _audit_tenant_library_dir(storage_root: Path, tenant_id: uuid.UUID) -> Path | None:
    """Verify `<storage_root>/tenants/<tenant>/assets/` has zero symlinks or escapes before reading."""
    lib_dir = asset_library.library_dir(storage_root, tenant_id)
    _ensure_confined_no_symlinks(lib_dir, storage_root, allow_missing_leaf=True)
    if not lib_dir.exists():
        return None
    if not lib_dir.is_dir():
        raise BrollResourceNotFoundError("resource not found")

    root_real = storage_root.resolve()
    for walk_root, dirs, files in os.walk(lib_dir, followlinks=False):
        base = Path(walk_root)
        if base.is_symlink() or not base.resolve().is_relative_to(root_real):
            raise BrollResourceNotFoundError("resource not found")
        for name in (*dirs, *files):
            entry = base / name
            if entry.is_symlink():
                raise BrollResourceNotFoundError("resource not found")
            if not entry.resolve().is_relative_to(root_real):
                raise BrollResourceNotFoundError("resource not found")
    return lib_dir


def _ffprobe_isolated(path: Path, *, demuxer: str, timeout_s: int = ingest.PROBE_TIMEOUT_S) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        raise BrollCompositorError("ffprobe is not installed")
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
    proc = _run_isolated(cmd, timeout_s=timeout_s)
    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrollValidationError("video metadata could not be decoded") from exc


def _probe_base_upload(path: Path) -> ingest.MediaInfo:
    try:
        family = ingest.sniff(path)
    except (ingest.UploadRejected, OSError) as exc:
        raise BrollValidationError("uploaded source is not a supported MP4, MOV, WebM, or MKV video") from exc

    expected_demuxer = ingest.FAMILY_DEMUXERS[family]
    info = _ffprobe_isolated(path, demuxer=expected_demuxer)
    fmt = info.get("format") or {}
    container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != expected_demuxer:
        raise BrollValidationError("uploaded source container did not match magic bytes")

    streams = info.get("streams") or []
    videos = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos or not audios:
        raise BrollValidationError("uploaded talking-head source requires both video and audio streams")

    v_stream = videos[0]
    a_stream = audios[0]
    v_codec = str(v_stream.get("codec_name") or "")
    a_codec = str(a_stream.get("codec_name") or "")
    if v_codec not in ingest.VIDEO_CODECS:
        raise BrollValidationError(f"unsupported video codec {v_codec}")

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
        raise BrollValidationError("uploaded video dimensions outside allowed bounds")

    try:
        duration_s = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    except (TypeError, ValueError) as exc:
        raise BrollValidationError("uploaded video has no readable duration") from exc
    if duration_s <= 0:
        raise BrollValidationError("uploaded video duration must be positive")

    return ingest.MediaInfo(
        container=container,
        duration_ms=max(1, round(duration_s * 1000)),
        width=width,
        height=height,
        fps=ingest._fps(v_stream),
        video_codec=v_codec,
        audio_codec=a_codec,
        rotation=ingest._rotation(v_stream),
    )


def _validate_broll_clip_isolated(path: Path) -> str:
    """Validate a B-roll video clip (no audio required) using magic bytes + isolated ffprobe."""
    if path.is_symlink() or not path.is_file():
        raise BrollValidationError("B-roll clip is missing or invalid")
    try:
        family = ingest.sniff(path)
    except (ingest.UploadRejected, OSError) as exc:
        raise BrollValidationError("B-roll clip is not an MP4, MOV, WebM, or MKV video") from exc

    expected_demuxer = ingest.FAMILY_DEMUXERS[family]
    info = _ffprobe_isolated(path, demuxer=expected_demuxer)
    fmt = info.get("format") or {}
    container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
    if container is None or container != expected_demuxer:
        raise BrollValidationError("B-roll clip container mismatch")

    streams = info.get("streams") or []
    videos = [
        s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not videos:
        raise BrollValidationError("B-roll clip has no video track")
    v_stream = videos[0]
    if v_stream.get("codec_name") not in ingest.VIDEO_CODECS:
        raise BrollValidationError("B-roll clip uses an unsupported video codec")
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
        raise BrollValidationError("B-roll clip dimensions out of bounds")
    try:
        duration_s = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    except (TypeError, ValueError) as exc:
        raise BrollValidationError("B-roll clip has no readable duration") from exc
    if duration_s <= 0:
        raise BrollValidationError("B-roll clip duration must be positive")
    return container


def _foreign_tenant_has_resource(
    storage_root: Path,
    tenant_id: uuid.UUID,
    subdir: str,
    resource_id: uuid.UUID,
) -> bool:
    tenants_dir = storage_root / "tenants"
    if not tenants_dir.is_dir():
        return False
    for child in tenants_dir.iterdir():
        if child.name == str(tenant_id) or not child.is_dir():
            continue
        if (child / subdir / str(resource_id)).exists():
            return True
    return False


def resolve_tenant_broll_job(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
    upload_id: uuid.UUID | str,
    *,
    session: Session | None = None,
) -> TenantBrollJobContext:
    """Validate tenant ownership, upload readiness, non-deleted state, and symlink-free path confinement."""
    t_uid = _parse_uuid_or_404(tenant_id)
    j_uid = _parse_uuid_or_404(job_id)
    u_uid = _parse_uuid_or_404(upload_id)

    if session is not None:
        job_row = session.get(Job, j_uid)
        if job_row is None or job_row.tenant_id != t_uid:
            raise BrollResourceNotFoundError("resource not found")
        upload_row = session.get(Upload, u_uid)
        if (
            upload_row is None
            or upload_row.tenant_id != t_uid
            or upload_row.deleted_at is not None
            or upload_row.status != UploadStatus.READY
        ):
            raise BrollResourceNotFoundError("resource not found")
        if job_row.source_upload_id is not None and job_row.source_upload_id != u_uid:
            raise BrollResourceNotFoundError("resource not found")
    elif _foreign_tenant_has_resource(storage_root, t_uid, "jobs", j_uid) or _foreign_tenant_has_resource(
        storage_root, t_uid, "uploads", u_uid
    ):
        raise BrollResourceNotFoundError("resource not found")

    job_dir = storage_root / "tenants" / str(t_uid) / "jobs" / str(j_uid)
    _ensure_confined_no_symlinks(job_dir, storage_root, allow_missing_leaf=True)

    src_path = ingest.source_path(storage_root, t_uid, u_uid)
    _ensure_confined_no_symlinks(src_path, storage_root, allow_missing_leaf=False)
    if not src_path.is_file():
        raise BrollResourceNotFoundError("resource not found")

    info = _probe_base_upload(src_path)
    sha256 = _sha256_file(src_path)
    return TenantBrollJobContext(
        tenant_id=t_uid,
        job_id=j_uid,
        upload_id=u_uid,
        job_dir=job_dir,
        source_path=src_path,
        source_info=info,
        source_sha256=sha256,
    )


def _resolve_explicit_upload_clip(
    storage_root: Path,
    tenant_id: uuid.UUID,
    asset_upload_id: uuid.UUID | str,
    *,
    session: Session | None = None,
) -> tuple[Path, str, Provenance]:
    u_uid = _parse_uuid_or_404(asset_upload_id)
    if session is not None:
        upload_row = session.get(Upload, u_uid)
        if (
            upload_row is None
            or upload_row.tenant_id != tenant_id
            or upload_row.deleted_at is not None
            or upload_row.status != UploadStatus.READY
        ):
            raise BrollResourceNotFoundError("resource not found")
    elif _foreign_tenant_has_resource(storage_root, tenant_id, "uploads", u_uid):
        raise BrollResourceNotFoundError("resource not found")

    src_path = ingest.source_path(storage_root, tenant_id, u_uid)
    _ensure_confined_no_symlinks(src_path, storage_root, allow_missing_leaf=False)
    if not src_path.is_file():
        raise BrollResourceNotFoundError("resource not found")

    container = _validate_broll_clip_isolated(src_path)
    prov = Provenance(source="upload", license="tenant-upload", upload_id=str(u_uid))
    return src_path, container, prov


class ProceduralBrollProvider:
    """Offline deterministic procedural B-roll MP4 generator (`1080x1920@30fps` H.264 `yuv420p`)."""

    name: str = "procedural-broll"

    def __init__(self, *, duration_s: float = 2.0, fps: int = 30) -> None:
        self.duration_s = duration_s
        self.fps = fps

    def fetch(
        self,
        query: str,
        index: int,
        out_dir: Path,
        width: int = 1080,
        height: int = 1920,
    ) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            raise BrollCompositorError("ffmpeg is not installed")

        digest = hashlib.sha256(f"{query}:{index}".encode()).digest()
        accent = (
            60 + (digest[0] % 160),
            80 + (digest[1] % 150),
            110 + (digest[2] % 130),
        )
        bg = (14 + (digest[3] % 24), 22 + (digest[4] % 28), 38 + (digest[5] % 32))
        bars = [0.28 + ((digest[6 + b] % 65) / 100.0) for b in range(5)]

        canvas_w = max(270, (width // 2) // 2 * 2)
        canvas_h = max(480, (height // 2) // 2 * 2)
        total_frames = max(15, round(self.duration_s * self.fps))
        title_font = ImageFont.truetype(str(FONT_PATH), max(18, canvas_w // 15))
        sub_font = ImageFont.truetype(str(FONT_PATH), max(14, canvas_w // 24))
        label = (query.strip() or f"visual-{index + 1}")[:36].upper()

        dest = out_dir / f"procedural_{index:02d}_{digest[:4].hex()}.mp4"
        tmp_dest = dest.with_suffix(".partial.mp4")
        tmp_raw = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex}.rgb")

        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "file",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{canvas_w}x{canvas_h}",
            "-r",
            str(self.fps),
            "-i",
            str(tmp_raw),
            "-vf",
            f"scale={width}:{height}:flags=lanczos,setsar=1,{BT709}",
            *BT709_OUT,
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(self.fps),
            "-f",
            "mp4",
            str(tmp_dest),
        ]

        try:
            with tmp_raw.open("wb") as raw_fh:
                for frame_idx in range(total_frames):
                    progress = min(1.0, (frame_idx + 1) / max(1, total_frames * 0.65))
                    ease = 1.0 - (1.0 - progress) ** 3
                    img = Image.new("RGB", (canvas_w, canvas_h), bg)
                    draw = ImageDraw.Draw(img)

                    # Subtle animated framing card and bar chart
                    pad_x = canvas_w // 10
                    card_top = canvas_h // 4
                    card_bottom = (canvas_h * 3) // 4
                    draw.rounded_rectangle(
                        [pad_x, card_top, canvas_w - pad_x, card_bottom],
                        radius=18,
                        fill=(bg[0] + 12, bg[1] + 16, bg[2] + 22),
                        outline=accent,
                        width=3,
                    )

                    chart_left = pad_x + 28
                    chart_right = canvas_w - pad_x - 28
                    chart_bottom = card_bottom - 40
                    chart_max_h = (card_bottom - card_top) - 130
                    slot_w = max(12, (chart_right - chart_left) // len(bars))
                    for b_idx, ratio in enumerate(bars):
                        wave = 0.04 * math.sin((frame_idx / self.fps) * math.tau + b_idx)
                        bar_h = max(8, int(chart_max_h * min(1.0, max(0.1, ratio * ease + wave))))
                        bx0 = chart_left + b_idx * slot_w + 6
                        bx1 = bx0 + max(8, slot_w - 14)
                        draw.rounded_rectangle(
                            [bx0, chart_bottom - bar_h, bx1, chart_bottom],
                            radius=6,
                            fill=accent,
                        )

                    draw.text((pad_x + 24, card_top + 24), label, font=title_font, fill=(245, 248, 255))
                    draw.text(
                        (pad_x + 24, card_top + 24 + int(title_font.size * 1.4)),
                        "AUTO B-ROLL VISUAL",
                        font=sub_font,
                        fill=(180, 198, 224),
                    )
                    raw_fh.write(img.tobytes())
            _run_isolated(cmd, timeout_s=60)
            os.replace(tmp_dest, dest)
        except BrollCompositorError:
            tmp_dest.unlink(missing_ok=True)
            raise
        except Exception as exc:
            tmp_dest.unlink(missing_ok=True)
            raise BrollCompositorError(f"procedural B-roll generation failed: {exc}") from exc
        finally:
            tmp_raw.unlink(missing_ok=True)

        return MediaResult(
            path=dest,
            kind="video",
            provenance=Provenance(
                source="procedural-broll",
                license="Video-Studio-Generated",
                author="Video Studio",
            ),
        )


def resolve_broll_assets(
    ctx: TenantBrollJobContext,
    planned: Sequence[PlannedBrollInsert],
    *,
    storage_root: Path,
    session: Session | None = None,
    stock_fetcher: broll.Fetch | None = None,
    procedural_provider: ProceduralBrollProvider | None = None,
    enable_procedural_fallback: bool = True,
) -> list[ResolvedBrollInsert]:
    """Resolve planned B-roll slots via priority chain and stage immutable job assets with SHA-256."""
    # Always audit tenant asset library up front so symlinked entries/sidecars never lurk undetected.
    lib_dir = _audit_tenant_library_dir(storage_root, ctx.tenant_id)
    if not planned:
        return []

    lib_fetch = asset_library.library_fetch(lib_dir) if lib_dir is not None else None
    proc_provider = procedural_provider or (ProceduralBrollProvider() if enable_procedural_fallback else None)

    assets_dir = ctx.job_dir / "assets"
    raw_fetch_dir = ctx.job_dir / "work" / "fetched_broll"
    assets_dir.mkdir(parents=True, exist_ok=True)
    raw_fetch_dir.mkdir(parents=True, exist_ok=True)

    resolved_list: list[ResolvedBrollInsert] = []
    for idx, item in enumerate(planned):
        clip_src: Path | None = None
        container: str | None = None
        prov: Provenance | None = None

        # Priority (a): explicit tenant-owned Upload (`asset_upload_id`)
        if item.asset_upload_id is not None:
            clip_src, container, prov = _resolve_explicit_upload_clip(
                storage_root,
                ctx.tenant_id,
                item.asset_upload_id,
                session=session,
            )

        # Priority (b): tenant's own B-roll library (`tenants/<tenant>/assets/`)
        if clip_src is None and lib_fetch is not None:
            try:
                lib_res = lib_fetch(item.query, idx, raw_fetch_dir)
                _ensure_confined_no_symlinks(lib_res.path, storage_root, allow_missing_leaf=False)
                container = _validate_broll_clip_isolated(lib_res.path)
                clip_src = lib_res.path
                prov = lib_res.provenance
            except BrollResourceNotFoundError:
                raise
            except (LookupError, BrollValidationError, asset_library.AssetRejected):
                clip_src = None

        # Priority (c): injected stock `Fetch`
        if clip_src is None and stock_fetcher is not None:
            try:
                stock_res = stock_fetcher(item.query, idx, raw_fetch_dir)
                if stock_res.path.is_symlink():
                    raise BrollValidationError("stock clip cannot be a symlink")
                container = _validate_broll_clip_isolated(stock_res.path)
                clip_src = stock_res.path
                prov = stock_res.provenance
            except Exception:  # noqa: BLE001 - provider miss/error falls back to procedural or talking head
                log.warning("stock B-roll fetch failed for %r; falling back", item.query, exc_info=True)
                clip_src = None

        # Priority (d): deterministic offline ProceduralBrollProvider
        if clip_src is None and proc_provider is not None:
            proc_res = proc_provider.fetch(item.query, idx, raw_fetch_dir)
            container = _validate_broll_clip_isolated(proc_res.path)
            clip_src = proc_res.path
            prov = proc_res.provenance

        if clip_src is None or container is None or prov is None:
            continue

        ext = clip_src.suffix.lower()
        if ext not in asset_library.VIDEO_SUFFIXES:
            ext = ".mp4" if container == "mov" else ".mkv"
        asset_id = f"broll_{idx:02d}"
        rel_path = f"assets/{asset_id}{ext}"
        staged_path = _stage_immutable_file(clip_src, ctx.job_dir / rel_path)
        sha256 = _sha256_file(staged_path)

        if not prov.source or not prov.license:
            raise BrollValidationError("resolved B-roll clip is missing provenance source or license")

        resolved_list.append(
            ResolvedBrollInsert(
                index=idx,
                start_ms=item.start_ms,
                end_ms=item.end_ms,
                query=item.query,
                layout=item.layout,
                requested_layout=item.requested_layout,
                source_mode=item.source_mode,
                asset_id=asset_id,
                clip_path=staged_path,
                rel_path=rel_path,
                container=container,
                sha256=sha256,
                provenance=prov,
            )
        )
    return resolved_list


def _stage_base_source(ctx: TenantBrollJobContext) -> tuple[Path, str]:
    ext = ".mp4" if ctx.source_info.container == "mov" else ".mkv"
    rel_path = f"assets/base_source{ext}"
    staged = _stage_immutable_file(ctx.source_path, ctx.job_dir / rel_path)
    return staged, rel_path


def build_broll_timeline(
    ctx: TenantBrollJobContext,
    inserts: Sequence[ResolvedBrollInsert],
    *,
    captions: Sequence[Caption] | None = None,
    caption_style: CaptionStyle | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
) -> Timeline:
    """Construct and validate the canonical `Timeline` recording every inserted B-roll clip's provenance."""
    _, base_rel = _stage_base_source(ctx)
    duration_ms = ctx.source_info.duration_ms
    base_prov = Provenance(
        source="upload",
        license="tenant-upload",
        upload_id=str(ctx.upload_id),
    )

    assets: list[Asset] = [
        Asset(
            id="base_video",
            kind="video",
            path=base_rel,
            sha256=ctx.source_sha256,
            provenance=base_prov,
        ),
        Asset(
            id="base_audio",
            kind="audio",
            path=base_rel,
            sha256=ctx.source_sha256,
            provenance=base_prov,
        ),
    ]
    items: list[VisualClip | AudioClip | Caption] = [
        VisualClip(
            asset_id="base_video",
            start_ms=0,
            duration_ms=duration_ms,
            motion="none",
        )
    ]

    for ins in inserts:
        slot_dur = ins.end_ms - ins.start_ms
        if slot_dur <= 0 or ins.end_ms > duration_ms:
            raise BrollValidationError("B-roll insert window exceeds base video duration")
        assets.append(
            Asset(
                id=ins.asset_id,
                kind="video",
                path=ins.rel_path,
                sha256=ins.sha256,
                provenance=ins.provenance,
            )
        )
        items.append(
            VisualClip(
                asset_id=ins.asset_id,
                start_ms=ins.start_ms,
                duration_ms=slot_dur,
                motion="none",
            )
        )

    items.append(
        AudioClip(
            asset_id="base_audio",
            start_ms=0,
            duration_ms=duration_ms,
            gain_db=0.0,
        )
    )

    for cue in captions or ():
        if cue.start_ms >= duration_ms:
            continue
        clamped_dur = min(cue.duration_ms, duration_ms - cue.start_ms)
        if clamped_dur <= 0:
            continue
        items.append(cue.model_copy(update={"duration_ms": clamped_dur}))

    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        assets=assets,
        items=items,
        caption_style=caption_style or _DEFAULT_CAPTION_STYLE,
    )
    return Timeline.model_validate_json(tl.model_dump_json())


def _hex_to_rgba(value: str) -> tuple[int, int, int, int]:
    raw = value.lstrip("#")
    r, g, b = (int(raw[i : i + 2], 16) for i in (0, 2, 4))
    alpha = int(raw[6:8], 16) if len(raw) == 8 else 255
    return r, g, b, alpha


def _render_word_highlight_png(
    words_in_cue: Sequence[str],
    active_idx: int,
    style: CaptionStyle,
    width: int,
    height: int,
    out: Path,
) -> CaptionImage:
    font = ImageFont.truetype(str(FONT_PATH), style.font_size)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    max_w = int(width * style.max_width_ratio)

    lines: list[list[tuple[int, str]]] = []
    for w_idx, token in enumerate(words_in_cue):
        if not lines:
            lines.append([(w_idx, token)])
            continue
        candidate = " ".join([*(tok for _, tok in lines[-1]), token])
        if probe.textlength(candidate, font=font) <= max_w:
            lines[-1].append((w_idx, token))
        else:
            lines.append([(w_idx, token)])

    line_h = int(style.font_size * 1.22)
    pad = style.font_size // 3 + style.stroke_width
    line_strs = [" ".join(tok for _, tok in ln) for ln in lines]
    text_w = max(int(probe.textlength(s, font=font)) for s in line_strs)
    box_w = text_w + 2 * pad
    box_h = line_h * len(lines) + 2 * pad

    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if style.box_color:
        draw.rounded_rectangle([0, 0, box_w - 1, box_h - 1], radius=pad, fill=_hex_to_rgba(style.box_color))

    base_fill = _hex_to_rgba(style.text_color)
    stroke_fill = _hex_to_rgba(style.stroke_color)
    space_w = draw.textlength(" ", font=font)

    for row_idx, ln in enumerate(lines):
        full_line = line_strs[row_idx]
        cursor_x = (box_w - draw.textlength(full_line, font=font)) / 2
        cursor_y = pad + row_idx * line_h
        for col_idx, (w_idx, token) in enumerate(ln):
            fill_rgba = _WORD_HIGHLIGHT_RGBA if w_idx == active_idx else base_fill
            draw.text(
                (cursor_x, cursor_y),
                token,
                font=font,
                fill=fill_rgba,
                stroke_width=style.stroke_width,
                stroke_fill=stroke_fill,
            )
            cursor_x += draw.textlength(token, font=font)
            if col_idx + 1 < len(ln):
                cursor_x += space_w

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    x = (width - box_w) // 2
    y = min(max(int(height * style.y_ratio) - box_h // 2, 0), height - box_h)
    return CaptionImage(out, x, y)


def _build_caption_overlays(tl: Timeline, work_dir: Path) -> list[tuple[float, float, CaptionImage]]:
    overlays: list[tuple[float, float, CaptionImage]] = []
    cap_dir = work_dir / "captions"
    cap_dir.mkdir(parents=True, exist_ok=True)

    for cue_idx, cue in enumerate(tl.captions()):
        cue_start = cue.start_ms
        cue_end = min(tl.duration_ms, cue.start_ms + cue.duration_ms)
        if cue_end <= cue_start:
            continue
        if cue.words:
            tokens = [w.text for w in cue.words]
            for w_idx, cw in enumerate(cue.words):
                w_start = max(cue_start, cw.start_ms)
                next_start = cue.words[w_idx + 1].start_ms if w_idx + 1 < len(cue.words) else cue_end
                w_end = min(cue_end, max(cw.end_ms, next_start))
                if w_end <= w_start:
                    continue
                ci = _render_word_highlight_png(
                    tokens,
                    w_idx,
                    tl.caption_style,
                    tl.width,
                    tl.height,
                    cap_dir / f"cue_{cue_idx:03d}_w_{w_idx:02d}.png",
                )
                overlays.append((w_start / 1000.0, w_end / 1000.0, ci))
        else:
            ci = render_caption_png(
                cue.text,
                tl.caption_style,
                tl.width,
                tl.height,
                cap_dir / f"cue_{cue_idx:03d}.png",
            )
            overlays.append((cue_start / 1000.0, cue_end / 1000.0, ci))
    return overlays


def render_uploaded_footage_with_broll(
    *,
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
    upload_id: uuid.UUID | str,
    words: Sequence[Word] = (),
    frequency: int = 40,
    default_layout: str = "cover",
    layout_cycle: Sequence[str] | None = None,
    slot_ms: int = 2400,
    manual_inserts: Sequence[BrollInsertSpec | dict] | None = None,
    captions: Sequence[Caption] | None = None,
    caption_style: CaptionStyle | None = None,
    session: Session | None = None,
    stock_fetcher: broll.Fetch | None = None,
    procedural_provider: ProceduralBrollProvider | None = None,
    enable_procedural_fallback: bool = True,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 240,
) -> BrollRenderResult:
    """End-to-end auto/manual B-roll planning, asset resolution, timeline provenance, and isolated FFmpeg render."""
    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        raise BrollCompositorError("ffmpeg is not installed")

    ctx = resolve_tenant_broll_job(
        storage_root,
        tenant_id,
        job_id,
        upload_id,
        session=session,
    )
    planned = plan_broll_inserts(
        words,
        total_ms=ctx.source_info.duration_ms,
        frequency=frequency,
        default_layout=default_layout,
        layout_cycle=layout_cycle,
        slot_ms=slot_ms,
        manual_inserts=manual_inserts,
    )
    resolved = resolve_broll_assets(
        ctx,
        planned,
        storage_root=storage_root,
        session=session,
        stock_fetcher=stock_fetcher,
        procedural_provider=procedural_provider,
        enable_procedural_fallback=enable_procedural_fallback,
    )
    tl = build_broll_timeline(
        ctx,
        resolved,
        captions=captions,
        caption_style=caption_style,
        width=width,
        height=height,
        fps=fps,
    )

    staged_base, _ = _stage_base_source(ctx)
    work_dir = ctx.job_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    inputs: list[str] = [
        "-protocol_whitelist",
        "file",
        "-f",
        ctx.source_info.container,
        "-i",
        str(staged_base),
    ]
    for ins in resolved:
        inputs += [
            "-stream_loop",
            "-1",
            "-protocol_whitelist",
            "file",
            "-f",
            ins.container,
            "-i",
            str(ins.clip_path),
        ]

    caption_overlays = _build_caption_overlays(tl, work_dir)
    first_caption_input = 1 + len(resolved)
    for _, _, cap_img in caption_overlays:
        inputs += [
            "-protocol_whitelist",
            "file",
            "-f",
            "png_pipe",
            "-i",
            str(cap_img.path),
        ]

    filters: list[str] = [
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},setsar=1,format=yuv420p,{BT709}[base_v]"
    ]
    broll_slots = [ins.to_broll_slot() for ins in resolved]
    broll_graph, cur_v = broll.broll_filter_complex(
        broll_slots,
        width=width,
        height=height,
        base_label="base_v",
        first_input=1,
    )
    if broll_graph:
        filters.append(broll_graph)

    for cap_idx, (c_start, c_end, cap_img) in enumerate(caption_overlays):
        nxt_v = f"vcap_{cap_idx}"
        filters.append(
            f"[{cur_v}][{first_caption_input + cap_idx}:v]overlay=x={cap_img.x}:y={cap_img.y}:"
            f"enable='gte(t,{c_start:.3f})*lt(t,{c_end:.3f})'[{nxt_v}]"
        )
        cur_v = nxt_v

    total_s = tl.duration_ms / 1000.0
    if ctx.source_info.audio_codec == "aac":
        audio_args = ["-map", "0:a:0", "-c:a", "copy"]
    else:
        audio_args = ["-map", "0:a:0", "-c:a", "aac", "-b:a", "160k", "-ar", "44100"]

    output_path = ctx.job_dir / "output.mp4"
    tmp_out = ctx.job_dir / f".output.{uuid.uuid4().hex}.partial.mp4"
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *inputs,
        "-filter_complex",
        ";".join(filters),
        "-map",
        f"[{cur_v}]",
        *audio_args,
        *BT709_OUT,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-t",
        f"{total_s:.3f}",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(tmp_out),
    ]
    try:
        _run_isolated(cmd, timeout_s=timeout_s)
        os.replace(tmp_out, output_path)
    finally:
        tmp_out.unlink(missing_ok=True)

    out_probe = _ffprobe_isolated(output_path, demuxer="mov")
    out_videos = [s for s in (out_probe.get("streams") or []) if s.get("codec_type") == "video"]
    if not out_videos or abs(ingest._fps(out_videos[0]) - fps) > 1.0:
        raise BrollCompositorError("rendered output FPS did not match timeline contract")

    try:
        probe_summary = verify_output(output_path, tl, tolerance_ms=150)
    except RenderError as exc:
        raise BrollCompositorError(str(exc)) from exc
    probe_summary["fps"] = ingest._fps(out_videos[0])

    timeline_path = ctx.job_dir / "timeline.json"
    manifest_path = ctx.job_dir / "broll_manifest.json"
    verify_path = ctx.job_dir / "verify.json"

    _atomic_write_text(timeline_path, tl.model_dump_json(indent=2))

    manifest_payload = {
        "job_id": str(ctx.job_id),
        "tenant_id": str(ctx.tenant_id),
        "source_upload_id": str(ctx.upload_id),
        "frequency": frequency,
        "duration_ms": tl.duration_ms,
        "insert_count": len(resolved),
        "inserts": [ins.to_manifest_entry() for ins in resolved],
        "planned": [asdict(p) for p in planned],
    }
    _atomic_write_text(manifest_path, json.dumps(manifest_payload, indent=2))

    verify_payload = {
        **probe_summary,
        "job_id": str(ctx.job_id),
        "tenant_id": str(ctx.tenant_id),
        "source_upload_id": str(ctx.upload_id),
        "timeline_asset_count": len(tl.assets),
        "insert_count": len(resolved),
        "inserts": [ins.to_manifest_entry() for ins in resolved],
    }
    _atomic_write_text(verify_path, json.dumps(verify_payload, indent=2))

    return BrollRenderResult(
        job_id=ctx.job_id,
        tenant_id=ctx.tenant_id,
        output_path=output_path,
        timeline_path=timeline_path,
        manifest_path=manifest_path,
        verify_path=verify_path,
        timeline=tl,
        inserts=resolved,
        verification=verify_payload,
    )


def check_upload_for_tenant(
    session: Session,
    tenant_id: uuid.UUID,
    upload_id: uuid.UUID | str,
    *,
    require_video: bool = True,
) -> Upload:
    """Return a ready, non-deleted Upload owned by `tenant_id`, else raise `BrollResourceNotFoundError` (404)."""
    uid = _parse_uuid_or_404(upload_id)
    row = session.get(Upload, uid)
    if row is None or row.tenant_id != tenant_id or row.deleted_at is not None:
        raise BrollResourceNotFoundError("upload not found")
    if row.status != UploadStatus.READY:
        raise BrollValidationError("upload is not ready")
    if require_video and ingest.upload_kind(row.filename) != "video":
        raise BrollValidationError("upload must be a video file")
    return row


def load_broll_manifest(storage_root: Path, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict:
    """Read and validate a tenant-owned job's `broll_manifest.json` under strict path confinement."""
    t_uid = _parse_uuid_or_404(tenant_id)
    j_uid = _parse_uuid_or_404(job_id)
    manifest_path = storage_root / "tenants" / str(t_uid) / "jobs" / str(j_uid) / "broll_manifest.json"
    resolved = _ensure_confined_no_symlinks(manifest_path, storage_root, allow_missing_leaf=False)
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrollResourceNotFoundError("B-roll manifest not found") from exc
    if not isinstance(payload, dict):
        raise BrollResourceNotFoundError("B-roll manifest not found")
    return payload
