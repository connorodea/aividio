"""Multi-format video & caption exports: 4:5 preset, paid 60 fps gate, palette GIF, VTT, and chroma captions."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session

from video_studio.captions import Cue, to_vtt, vtt_timestamp
from video_studio.db import Job
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.quotas import (
    PLANS,
    RESOLUTION_ORDER,
    RESOLUTION_SHORT_SIDES,
    Plan,
    ResolutionTier,
    allowed_resolutions_for_plan,
    normalize_resolution,
    plan_allows_resolution,
)
from video_studio.render import BT709, BT709_OUT, render_caption_png
from video_studio.timeline import Caption, CaptionStyle

PresetName = Literal["vertical", "portrait", "portrait45", "square", "landscape"]

ASPECT_PRESETS: dict[str, tuple[int, int]] = {
    "vertical": (1080, 1920),
    "portrait": (1080, 1920),
    "portrait45": (1080, 1350),
    "square": (1080, 1080),
    "landscape": (1920, 1080),
}
ALLOWED_FPS: tuple[int, ...] = (30, 60)
ALLOWED_RESOLUTIONS: tuple[ResolutionTier, ...] = RESOLUTION_ORDER

KNOWN_EXPORT_FILENAMES: tuple[str, ...] = (
    "output.mp4",
    "output_portrait45.mp4",
    "output_square.mp4",
    "output_landscape.mp4",
    "output_60fps.mp4",
    "output_1440p.mp4",
    "output_2160p.mp4",
    "captions.srt",
    "captions.vtt",
    "preview.gif",
    "captions_greenscreen.mp4",
    "timeline.json",
    "verify.json",
)

_SAFE_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_FFMPEG_THREADS = ("-threads", "2")


class ExportFormatError(RuntimeError):
    """Raised when source media is missing, unreadable, or an FFmpeg/FFprobe export fails."""


class ExportPlanRestrictionError(PermissionError):
    """Raised when an export option (such as 60 fps) requires a paid subscription plan."""


class ExportResourceNotFoundError(LookupError):
    """Raised with 404 semantics when a job ID, path, or symlink violates tenant isolation."""


@dataclass(frozen=True)
class ExportOptions:
    preset: PresetName = "portrait"
    fps: Literal[30, 60] = 30
    resolution: ResolutionTier = "1080p"
    include_gif: bool = False
    include_greenscreen_captions: bool = False
    include_vtt: bool = True
    chroma_hex: str = "#00FF00"
    gif_width: int = 540
    gif_fps: int = 15
    gif_max_duration_ms: int = 15_000

    def __post_init__(self) -> None:
        if isinstance(self.resolution, str):
            object.__setattr__(self, "resolution", normalize_resolution(self.resolution))
        _validate_options_fields(self)


def resolve_export_dimensions(preset: str, resolution: str = "1080p") -> tuple[int, int]:
    """Compute even pixel (width, height) for a `(preset, resolution)` pair preserving exact aspect ratio."""
    if preset not in ASPECT_PRESETS:
        raise ValueError(f"unsupported export preset: {preset}")
    tier = normalize_resolution(resolution)
    base_w, base_h = ASPECT_PRESETS[preset]
    short_side = RESOLUTION_SHORT_SIDES[tier]
    base_short = min(base_w, base_h)
    w = max(2, round(base_w * short_side / base_short / 2) * 2)
    h = max(2, round(base_h * short_side / base_short / 2) * 2)
    return w, h


def _validate_options_fields(options: ExportOptions) -> None:
    if options.preset not in ASPECT_PRESETS:
        raise ValueError(f"unsupported export preset: {options.preset}")
    if type(options.fps) is not int or options.fps not in ALLOWED_FPS:
        raise ValueError(f"fps must be one of {ALLOWED_FPS}")
    if options.resolution not in ALLOWED_RESOLUTIONS:
        raise ValueError(f"resolution must be one of {ALLOWED_RESOLUTIONS}")
    if not isinstance(options.chroma_hex, str) or not _HEX_COLOR_RE.fullmatch(options.chroma_hex):
        raise ValueError("chroma_hex must match ^#[0-9A-Fa-f]{6}$")
    if type(options.gif_width) is not int or not (64 <= options.gif_width <= 1920) or options.gif_width % 2 != 0:
        raise ValueError("gif_width must be an even integer within [64, 1920]")
    if type(options.gif_fps) is not int or not (1 <= options.gif_fps <= 30):
        raise ValueError("gif_fps must be an integer within [1, 30]")
    if type(options.gif_max_duration_ms) is not int or options.gif_max_duration_ms <= 0:
        raise ValueError("gif_max_duration_ms must be a positive integer")


_DEFAULT_EXPORT_OPTIONS = ExportOptions()
_DEFAULT_PRO_PLAN = PLANS["pro"]


def validate_export_for_plan(options: ExportOptions, plan: Plan) -> tuple[int, int]:
    """Validate ExportOptions and enforce per-plan gates (60 fps paid gate; 1440p/2160p resolution caps)."""
    _validate_options_fields(options)
    if options.fps == 60 and plan.name == "free":
        raise ExportPlanRestrictionError("60 fps export requires a paid plan")
    if not plan_allows_resolution(plan, options.resolution):
        raise ExportPlanRestrictionError(
            f"{options.resolution} export is not allowed on the '{plan.name}' plan "
            f"(plan allows up to {plan.max_export_resolution})"
        )
    return resolve_export_dimensions(options.preset, options.resolution)


def export_capabilities_for_plan(plan: Plan) -> dict[str, object]:
    """Describe the export resolutions, frame rates, presets, and duration caps allowed on `plan`."""
    allowed_res = list(allowed_resolutions_for_plan(plan))
    allowed_fps = [30] if plan.name == "free" else [30, 60]
    presets: dict[str, dict[str, dict[str, object]]] = {}
    for preset_name in ("vertical", "portrait45", "square", "landscape"):
        presets[preset_name] = {}
        for tier in ALLOWED_RESOLUTIONS:
            w, h = resolve_export_dimensions(preset_name, tier)
            presets[preset_name][tier] = {
                "width": w,
                "height": h,
                "allowed": tier in allowed_res,
            }
    return {
        "plan": plan.name,
        "max_export_resolution": plan.max_export_resolution,
        "allowed_resolutions": allowed_res,
        "allowed_fps": allowed_fps,
        "max_video_seconds": plan.max_video_seconds,
        "max_upload_seconds": plan.max_upload_seconds,
        "monthly_render_seconds": plan.monthly_render_seconds,
        "presets": presets,
    }


def _escape_vtt_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k))}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


def _binary(name: Literal["ffmpeg", "ffprobe"]) -> str:
    exe = shutil.which(name, path=_scrubbed_env().get("PATH"))
    if not exe:
        raise ExportFormatError(f"{name} is not installed")
    return exe


def _run_media_cmd(cmd: list[str], *, timeout_s: int) -> subprocess.CompletedProcess[str]:
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    try:
        proc = run_bounded(
            cmd,
            timeout=timeout_s,
            env=_scrubbed_env(),
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExportFormatError(f"{Path(cmd[0]).name} timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise ExportFormatError(f"{Path(cmd[0]).name} {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc

    if proc.returncode != 0:
        tail = str(proc.stderr)[-1800:].strip()
        raise ExportFormatError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}): {tail}")
    return subprocess.CompletedProcess(cmd, proc.returncode, str(proc.stdout), str(proc.stderr))


@contextmanager
def _atomic_sibling_path(dst_path: Path) -> Iterator[Path]:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst.suffix or ".tmp"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        yield tmp
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def write_captions_vtt(
    captions_or_cues: Sequence[Caption | Cue],
    out_vtt_path: Path,
    *,
    include_word_timings: bool = False,
) -> Path:
    """Write standard or karaoke word-timed WebVTT captions atomically to out_vtt_path."""
    dst = Path(out_vtt_path)
    if not include_word_timings:
        cues = [
            item if isinstance(item, Cue) else Cue(item.text, item.start_ms, item.duration_ms)
            for item in captions_or_cues
        ]
        vtt_payload = to_vtt(cues)
    else:
        blocks: list[str] = []
        for item in captions_or_cues:
            header = f"{vtt_timestamp(item.start_ms)} --> {vtt_timestamp(item.start_ms + item.duration_ms)}"
            if isinstance(item, Caption) and item.words:
                word_line = " ".join(
                    f"<{vtt_timestamp(w.start_ms)}><c>{_escape_vtt_text(w.text)}</c>" for w in item.words
                )
            elif isinstance(item, Cue) and item.words:
                word_line = " ".join(f"<{vtt_timestamp(ws)}><c>{_escape_vtt_text(wt)}</c>" for wt, ws, _ in item.words)
            else:
                word_line = _escape_vtt_text(item.text)
            blocks.append(f"{header}\n{word_line}\n")
        vtt_payload = "WEBVTT\n\n" + "\n".join(blocks)

    with _atomic_sibling_path(dst) as tmp_vtt:
        tmp_vtt.write_text(vtt_payload, encoding="utf-8")
    return dst


def resolve_tenant_export_dir(
    storage_root: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    session: Session,
    subpath: str | Path | None = None,
) -> Path:
    """Resolve a tenant's job export directory (or confined child path) with strict 404 isolation."""
    if not isinstance(tenant_id, uuid.UUID) or not isinstance(job_id, uuid.UUID):
        raise ExportResourceNotFoundError("job not found")

    job = session.get(Job, job_id)
    if job is None or job.tenant_id != tenant_id:
        raise ExportResourceNotFoundError("job not found")

    base_root = Path(storage_root).resolve()
    raw_tenants_dir = base_root / "tenants"
    if raw_tenants_dir.is_symlink():
        raise ExportResourceNotFoundError("job not found")
    tenants_candidate = raw_tenants_dir / str(tenant_id)
    direct_candidate = base_root / str(tenant_id)
    raw_tenant_dir = (
        tenants_candidate if (tenants_candidate.exists() and not direct_candidate.exists()) else direct_candidate
    )
    if raw_tenant_dir.is_symlink():
        raise ExportResourceNotFoundError("job not found")
    tenant_root = raw_tenant_dir.resolve()
    if tenant_root == base_root or not tenant_root.is_relative_to(base_root):
        raise ExportResourceNotFoundError("job not found")

    jobs_candidate = tenant_root / "jobs" / str(job_id)
    flat_candidate = tenant_root / str(job_id)
    chosen = flat_candidate if (flat_candidate.exists() and not jobs_candidate.exists()) else jobs_candidate
    if chosen.is_symlink():
        raise ExportResourceNotFoundError("job not found")

    try:
        job_dir = chosen.resolve()
    except OSError as exc:
        raise ExportResourceNotFoundError("job not found") from exc

    if job_dir == tenant_root or not job_dir.is_relative_to(tenant_root):
        raise ExportResourceNotFoundError("job not found")

    if subpath is None:
        return job_dir

    rel_str = os.fspath(subpath)
    if not isinstance(rel_str, str) or "\x00" in rel_str or not rel_str.strip():
        raise ExportResourceNotFoundError("export file not found")
    rel = Path(rel_str)
    if rel.is_absolute():
        raise ExportResourceNotFoundError("export file not found")

    raw_child = job_dir / rel
    try:
        resolved_child = raw_child.resolve()
    except OSError as exc:
        raise ExportResourceNotFoundError("export file not found") from exc

    if resolved_child == job_dir or not resolved_child.is_relative_to(job_dir):
        raise ExportResourceNotFoundError("export file not found")
    return resolved_child


def list_tenant_export_files(
    storage_root: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    session: Session,
) -> dict[str, Path]:
    """Return available tenant-scoped export artifacts (including captions.vtt, GIF, and preset MP4s)."""
    job_dir = resolve_tenant_export_dir(storage_root, tenant_id, job_id, session=session)
    if not job_dir.is_dir():
        return {}

    manifest: dict[str, Path] = {}
    for name in KNOWN_EXPORT_FILENAMES:
        entry = job_dir / name
        if entry.is_symlink():
            try:
                resolved_link = entry.resolve()
            except OSError as exc:
                raise ExportResourceNotFoundError("export file not found") from exc
            if not resolved_link.is_relative_to(job_dir):
                raise ExportResourceNotFoundError("export file not found")
        if entry.is_file():
            resolved = entry.resolve()
            if not resolved.is_relative_to(job_dir):
                raise ExportResourceNotFoundError("export file not found")
            manifest[name] = resolved
    return manifest


@dataclass(frozen=True)
class ExportProbeReport:
    output_path: Path
    format_name: str
    video_codec: str
    audio_codec: str | None
    width: int
    height: int
    r_frame_rate: str
    nb_frames: int
    duration_ms: int
    size_bytes: int
    pix_fmt: str | None


def _parse_rate_fps(rate_str: str) -> float:
    num_s, _, den_s = rate_str.partition("/")
    try:
        num = float(num_s)
        den = float(den_s or "1")
        if den > 0 and num > 0:
            return num / den
    except ValueError:
        pass
    return 30.0


def probe_export(media_path: Path, *, timeout_s: int = 60) -> ExportProbeReport:
    """Inspect an exported MP4 or GIF via process-isolated ffprobe with frame counting."""
    target = Path(media_path)
    if not target.is_file():
        raise ExportFormatError(f"media file not found: {target}")

    proc = _run_media_cmd(
        [
            _binary("ffprobe"),
            "-hide_banner",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-count_frames",
            "-show_entries",
            "stream=index,codec_type,codec_name,width,height,r_frame_rate,nb_read_frames,nb_frames,pix_fmt,duration"
            ":format=format_name,duration,size",
            "-of",
            "json",
            str(target),
        ],
        timeout_s=timeout_s,
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ExportFormatError("ffprobe returned invalid JSON") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise ExportFormatError(f"no video stream found in {target.name}")
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    r_frame_rate = str(v_stream.get("r_frame_rate") or "0/0")
    nb_frames = int(v_stream.get("nb_read_frames") or v_stream.get("nb_frames") or 0)

    dur_s = 0.0
    for raw_dur in (fmt.get("duration"), v_stream.get("duration")):
        if raw_dur is not None:
            try:
                cand = float(raw_dur)
                if math.isfinite(cand) and cand > 0:
                    dur_s = cand
                    break
            except (TypeError, ValueError):
                continue
    if dur_s <= 0 and nb_frames > 0:
        dur_s = nb_frames / _parse_rate_fps(r_frame_rate)

    size_bytes = int(fmt.get("size") or target.stat().st_size)
    return ExportProbeReport(
        output_path=target,
        format_name=str(fmt.get("format_name") or ""),
        video_codec=str(v_stream.get("codec_name") or ""),
        audio_codec=str(a_stream.get("codec_name")) if a_stream and a_stream.get("codec_name") else None,
        width=int(v_stream.get("width") or 0),
        height=int(v_stream.get("height") or 0),
        r_frame_rate=r_frame_rate,
        nb_frames=nb_frames,
        duration_ms=round(dur_s * 1000.0),
        size_bytes=size_bytes,
        pix_fmt=str(v_stream.get("pix_fmt")) if v_stream.get("pix_fmt") else None,
    )


def render_export_preset_mp4(
    src_mp4: Path,
    out_mp4: Path,
    *,
    options: ExportOptions = _DEFAULT_EXPORT_OPTIONS,
    plan: Plan = _DEFAULT_PRO_PLAN,
    timeout_s: int = 240,
) -> ExportProbeReport:
    """Scale and center-crop an MP4 into the requested aspect preset (e.g. portrait45) and CFR (30 or paid 60 fps)."""
    target_w, target_h = validate_export_for_plan(options, plan)
    src = Path(src_mp4)
    src_info = probe_export(src, timeout_s=min(timeout_s, 60))
    if src_info.duration_ms <= 0:
        raise ExportFormatError("source MP4 has invalid duration")

    dst = Path(out_mp4)
    is_uhd = max(target_w, target_h) > 1920
    vf = (
        f"scale=w={target_w}:h={target_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={target_w}:{target_h},fps={options.fps},setsar=1,format=yuv420p,{BT709}"
    )
    dur_s = src_info.duration_ms / 1000.0
    uhd_tune = ["-tune", "zerolatency"] if is_uhd else []

    with _atomic_sibling_path(dst) as tmp_mp4:
        if src_info.audio_codec is not None:
            audio_inputs: list[str] = []
            maps = ["-map", "0:v:0", "-map", "0:a:0"]
        else:
            audio_inputs = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            maps = ["-map", "0:v:0", "-map", "1:a:0"]

        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                "-protocol_whitelist",
                "file",
                "-i",
                str(src),
                *audio_inputs,
                "-vf",
                vf,
                *maps,
                "-t",
                f"{dur_s:.6f}",
                *BT709_OUT,
                *_FFMPEG_THREADS,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                *uhd_tune,
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(options.fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            ],
            timeout_s=timeout_s,
        )

    report = probe_export(dst, timeout_s=min(timeout_s, 60))
    if (report.width, report.height) != (target_w, target_h):
        raise ExportFormatError(f"exported dimensions {report.width}x{report.height} != {target_w}x{target_h}")
    if report.r_frame_rate != f"{options.fps}/1":
        raise ExportFormatError(f"exported r_frame_rate {report.r_frame_rate} != {options.fps}/1")
    if report.video_codec != "h264" or report.audio_codec != "aac":
        raise ExportFormatError(f"unexpected codecs video={report.video_codec} audio={report.audio_codec}")
    if abs(report.duration_ms - src_info.duration_ms) > 150:
        raise ExportFormatError(
            f"exported duration {report.duration_ms}ms drifted from source {src_info.duration_ms}ms"
        )
    return report


def render_gif_export(
    src_mp4: Path,
    out_gif: Path,
    *,
    width: int = 540,
    fps: int = 15,
    start_ms: int = 0,
    max_duration_ms: int = 15_000,
    timeout_s: int = 180,
) -> ExportProbeReport:
    """Export an animated GIF using Lanczos scaling + palettegen/paletteuse dithering."""
    if type(width) is not int or not (64 <= width <= 1920) or width % 2 != 0:
        raise ValueError("width must be an even integer within [64, 1920]")
    if type(fps) is not int or not (1 <= fps <= 30):
        raise ValueError("fps must be an integer within [1, 30]")
    if start_ms < 0 or max_duration_ms <= 0:
        raise ValueError("start_ms must be >= 0 and max_duration_ms must be > 0")

    src = Path(src_mp4)
    probe_export(src, timeout_s=min(timeout_s, 60))
    dst = Path(out_gif)

    filter_complex = (
        f"[0:v]fps={fps},scale={width}:-2:flags=lanczos,split[s0][s1];"
        f"[s0]palettegen=stats_mode=diff[p];"
        f"[s1][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle[gout]"
    )
    seek_args = ["-ss", f"{start_ms / 1000.0:.4f}"] if start_ms > 0 else []

    with _atomic_sibling_path(dst) as tmp_gif:
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                *seek_args,
                "-t",
                f"{max_duration_ms / 1000.0:.4f}",
                "-protocol_whitelist",
                "file",
                "-i",
                str(src),
                "-filter_complex",
                filter_complex,
                "-map",
                "[gout]",
                *_FFMPEG_THREADS,
                "-loop",
                "0",
                str(tmp_gif),
            ],
            timeout_s=timeout_s,
        )

    report = probe_export(dst, timeout_s=min(timeout_s, 60))
    if report.video_codec != "gif":
        raise ExportFormatError(f"expected gif codec, got {report.video_codec}")
    if report.width != width:
        raise ExportFormatError(f"expected gif width {width}, got {report.width}")
    if report.nb_frames < 2:
        raise ExportFormatError(f"expected animated gif with >= 2 frames, got {report.nb_frames}")
    return report


def render_greenscreen_captions_mp4(
    captions: Sequence[Caption],
    out_mp4: Path,
    *,
    duration_ms: int,
    options: ExportOptions = _DEFAULT_EXPORT_OPTIONS,
    plan: Plan = _DEFAULT_PRO_PLAN,
    style: CaptionStyle | None = None,
    audio_path: Path | None = None,
    timeout_s: int = 240,
) -> ExportProbeReport:
    """Render crisp stroked captions over a solid chroma background (default #00FF00) for NLE keying."""
    target_w, target_h = validate_export_for_plan(options, plan)
    if duration_ms <= 0:
        raise ValueError("duration_ms must be positive")
    if audio_path is not None and not Path(audio_path).is_file():
        raise ExportFormatError(f"audio_path not found: {audio_path}")

    eff_style = (
        style
        if style is not None
        else CaptionStyle(text_color="#FFFFFF", stroke_color="#000000", stroke_width=6, box_color=None)
    )
    dst = Path(out_mp4)
    dst.parent.mkdir(parents=True, exist_ok=True)
    duration_s = max(0.05, duration_ms / 1000.0)
    chroma_rrggbb = options.chroma_hex.lstrip("#").upper()

    with tempfile.TemporaryDirectory(prefix=".gs_export_", dir=str(dst.parent)) as raw_work_dir:
        work_dir = Path(raw_work_dir)
        inputs: list[str] = [
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x{chroma_rrggbb}:s={target_w}x{target_h}:r={options.fps}:d={duration_s:.6f}",
        ]
        if audio_path is not None:
            inputs += ["-protocol_whitelist", "file", "-i", str(audio_path)]
        else:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

        filters: list[str] = ["[0:v]format=rgba[bg]"]
        v_cur = "bg"
        first_cap_input = 2
        for i, cap in enumerate(captions):
            cap_png = work_dir / f"gs_cap_{i:03d}.png"
            ci = render_caption_png(cap.text, eff_style, target_w, target_h, cap_png)
            inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(ci.path)]
            start_s = cap.start_ms / 1000.0
            end_s = (cap.start_ms + cap.duration_ms) / 1000.0
            nxt = f"vgs_{i}"
            filters.append(
                f"[{v_cur}][{first_cap_input + i}:v]overlay=x={ci.x}:y={ci.y}:"
                f"enable='gte(t,{start_s:.4f})*lt(t,{end_s:.4f})'[{nxt}]"
            )
            v_cur = nxt

        filters.append(f"[{v_cur}]format=yuv420p,{BT709}[vfinal]")
        filter_script = work_dir / "gs_filters.txt"
        filter_script.write_text(";\n".join(filters), encoding="utf-8")

        rendered_mp4 = work_dir / "rendered_gs.mp4"
        uhd_tune = ["-tune", "zerolatency"] if max(target_w, target_h) > 1920 else []
        _run_media_cmd(
            [
                _binary("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-y",
                *inputs,
                "-/filter_complex",
                str(filter_script),
                "-map",
                "[vfinal]",
                "-map",
                "1:a:0",
                "-t",
                f"{duration_s:.6f}",
                *BT709_OUT,
                *_FFMPEG_THREADS,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                *uhd_tune,
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(options.fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-movflags",
                "+faststart",
                str(rendered_mp4),
            ],
            timeout_s=timeout_s,
        )

        report = probe_export(rendered_mp4, timeout_s=min(timeout_s, 60))
        if (report.width, report.height) != (target_w, target_h):
            raise ExportFormatError(f"greenscreen dimensions {report.width}x{report.height} != {target_w}x{target_h}")
        if report.r_frame_rate != f"{options.fps}/1":
            raise ExportFormatError(f"greenscreen r_frame_rate {report.r_frame_rate} != {options.fps}/1")
        if report.video_codec != "h264" or report.audio_codec != "aac":
            raise ExportFormatError(f"unexpected codecs video={report.video_codec} audio={report.audio_codec}")
        if abs(report.duration_ms - duration_ms) > 150:
            raise ExportFormatError(
                f"greenscreen duration {report.duration_ms}ms drifted from requested {duration_ms}ms"
            )

        os.replace(rendered_mp4, dst)

    return ExportProbeReport(
        output_path=dst,
        format_name=report.format_name,
        video_codec=report.video_codec,
        audio_codec=report.audio_codec,
        width=report.width,
        height=report.height,
        r_frame_rate=report.r_frame_rate,
        nb_frames=report.nb_frames,
        duration_ms=report.duration_ms,
        size_bytes=report.size_bytes,
        pix_fmt=report.pix_fmt,
    )
