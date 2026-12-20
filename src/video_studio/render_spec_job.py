"""Deterministic FFmpeg compositor runner and frame previewer for RenderSpec v1.

Adapts ``RenderSpec`` directly into ``video_studio.timeline.Timeline`` and
``video_studio.graphics.creative_spec.CreativeSpec`` and renders via
``video_studio.render.render(..., deterministic=True)``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from video_studio.asset_library import VIDEO_SUFFIXES, library_dir
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus, session_scope, utcnow
from video_studio.graphics.creative_spec import compile_scene, image_refs
from video_studio.graphics.render import GraphicsRenderError, render_scene
from video_studio.ingest import source_path
from video_studio.objectstore import S3ObjectStore, from_settings, object_key, upload_key
from video_studio.pipeline import Cancelled
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.provider_materialize import ProviderHandler, materialize_provider_clip
from video_studio.providers.budget import CostBudget
from video_studio.render import (
    RenderError,
    _ffmpeg,
    _hex_rgba,
    _run,
    probe,
    render,
    render_caption_png,
    render_card_png,
    verify_output,
)
from video_studio.render_filters import ClipFilterSpec, build_filter_graph
from video_studio.render_spec import (
    AudioClipSpec,
    CaptionClipSpec,
    ImageClipSpec,
    LumaClipSpec,
    MotionClipSpec,
    RenderSpec,
    ShapeClipSpec,
    TextClipSpec,
    VideoClipSpec,
    build_combined_motion_spec,
)
from video_studio.render_transforms import (
    LumaMatteSpec,
    OverlayTransitionSpec,
    TransformSpec,
    build_clip_transform_filters,
    build_luma_alphamerge_graph,
    build_luma_matte_source_filter,
    build_overlay_transition_graph,
    build_shape_filter_graph,
    build_speed_audio_filter,
    overlay_position_expressions,
    resolve_target_box,
)
from video_studio.storage import DOWNLOADABLE, job_dir
from video_studio.studio import usage as meter
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    Card,
    CutFx,
    Provenance,
    Timeline,
    VisualClip,
)
from video_studio.usage import RESERVED_RENDER_MS, TIMELINE_RENDER_KIND

if TYPE_CHECKING:
    from video_studio.studio.jobs import Context

log = logging.getLogger(__name__)

OUTPUT_FILES = {"mp4": "output.mp4", "mov": "output.mov", "webm": "output.webm"}

_DETERMINISTIC_X264 = "threads=1:sliced-threads=0:non-deterministic=0"
_BITEXACT_FLAGS = ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact", "-map_metadata", "-1"]


def _sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _write_solid_png(path: Path, width: int, height: int, hex_color: str) -> str:
    rgba = _hex_rgba(hex_color)
    img = Image.new("RGBA", (width, height), rgba).convert("RGB")
    img.save(path, format="PNG", compress_level=6)
    return _sha256_file(path)


def _generate_audio_wav(
    path: Path,
    *,
    duration_ms: int,
    sample_rate: int,
    channels: int,
    tone_hz: float | None = None,
    fade_in_ms: int = 0,
    fade_out_ms: int = 0,
    timeout_s: int = 60,
) -> str:
    dur_s = duration_ms / 1000
    cl = "mono" if channels == 1 else "stereo"
    if tone_hz is not None:
        src_filter = f"sine=frequency={tone_hz:.6g}:sample_rate={sample_rate}:duration={dur_s:.6f}"
        af_parts = [f"aformat=sample_rates={sample_rate}:channel_layouts={cl}"]
    else:
        src_filter = f"anullsrc=r={sample_rate}:cl={cl}"
        af_parts = [f"atrim=0:{dur_s:.6f}"]
    if fade_in_ms > 0:
        af_parts.append(f"afade=t=in:st=0:d={fade_in_ms / 1000:.6f}")
    if fade_out_ms > 0:
        st = max(0.0, (duration_ms - fade_out_ms) / 1000)
        af_parts.append(f"afade=t=out:st={st:.6f}:d={fade_out_ms / 1000:.6f}")
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            src_filter,
            "-af",
            ",".join(af_parts),
            "-t",
            f"{dur_s:.6f}",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            str(channels),
            str(path),
        ],
        timeout_s,
    )
    return _sha256_file(path)


def _copy_safe_file(src: Path, dest: Path, expected_sha256: str | None = None) -> str:
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    hasher = hashlib.sha256()
    with os.fdopen(fd, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RenderError("source asset is not a regular file")
        with dest.open("wb") as writer:
            while chunk := reader.read(1 << 20):
                hasher.update(chunk)
                writer.write(chunk)
    digest = hasher.hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        dest.unlink(missing_ok=True)
        raise RenderError("source asset digest mismatch")
    return digest


def _stage_upload(
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    upload_id: uuid.UUID,
    dest_dir: Path,
    *,
    expected_sha256: str | None = None,
    object_store: S3ObjectStore | None = None,
) -> tuple[Path, Upload, str]:
    row = db.scalar(
        select(Upload).where(
            Upload.id == upload_id,
            Upload.tenant_id == tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    )
    if row is None:
        raise RenderError(f"upload {upload_id} is unavailable")
    if expected_sha256 is not None and row.sha256 != expected_sha256:
        raise RenderError(f"upload {upload_id} digest mismatch")
    suffix = Path(row.filename).suffix.lower() or ".bin"
    dest = dest_dir / f"upload_{upload_id.hex}{suffix}"
    if not dest.exists():
        if object_store is not None:
            object_store.get_file(upload_key(tenant_id, upload_id), dest)
            digest = _sha256_file(dest)
            if row.sha256 and digest != row.sha256:
                dest.unlink(missing_ok=True)
                raise RenderError(f"upload {upload_id} object digest mismatch")
        else:
            src = source_path(data_dir, tenant_id, upload_id)
            if not src.is_file():
                raise RenderError(f"upload {upload_id} file is missing")
            digest = _copy_safe_file(src, dest, expected_sha256=row.sha256 or expected_sha256)
    else:
        digest = _sha256_file(dest)
    return dest, row, digest


def _stage_tenant_asset(
    tenant_id: uuid.UUID,
    data_dir: Path,
    asset_name: str,
    dest_dir: Path,
    *,
    expected_sha256: str | None = None,
) -> tuple[Path, str]:
    base = library_dir(data_dir, tenant_id).resolve()
    src = base / asset_name
    if (
        Path(asset_name).suffix.lower() not in VIDEO_SUFFIXES
        or not src.is_file()
        or src.is_symlink()
        or src.resolve().parent != base
    ):
        raise RenderError(f"tenant asset {asset_name!r} is unavailable")
    dest = dest_dir / f"asset_{asset_name}"
    if not dest.exists():
        digest = _copy_safe_file(src, dest, expected_sha256=expected_sha256)
    else:
        digest = _sha256_file(dest)
        if expected_sha256 is not None and digest != expected_sha256:
            raise RenderError(f"tenant asset {asset_name!r} digest mismatch")
    return dest, digest


def _fit_filter(width: int, height: int, fit: str, bg_hex: str) -> str:
    if fit == "fill":
        return f"scale={width}:{height}:flags=lanczos,setsar=1"
    if fit == "contain":
        bg = bg_hex.lstrip("#")[:6]
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x{bg},setsar=1"
        )
    return f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height},setsar=1"


@dataclass(frozen=True)
class _OverlayItem:
    path: Path
    start_ms: int
    end_ms: int
    x_expr: str
    y_expr: str
    opacity: float = 1.0
    is_still: bool = True
    transition_in: OverlayTransitionSpec | None = None
    transition_out: OverlayTransitionSpec | None = None
    luma_matte_path: Path | None = None
    luma_invert: bool = False
    luma_feather_px: int = 0
    matte_w: int = 0
    matte_h: int = 0


def _render_lavfi_png(filter_graph: str, dest: Path, *, timeout_s: int = 60) -> str:
    """Render one deterministic bitexact RGBA/gray PNG from a pure FFmpeg ``lavfi`` filter graph."""
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            filter_graph,
            "-frames:v",
            "1",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            str(dest),
        ],
        timeout_s,
    )
    return _sha256_file(dest)


def _prepare_still_clip(
    src: Path,
    dest: Path,
    *,
    canvas_w: int,
    canvas_h: int,
    fit: str,
    bg_hex: str,
    transform: TransformSpec | None,
    filters: list[ClipFilterSpec],
    luma_matte_path: Path | None,
    luma_invert: bool,
    luma_feather_px: int,
    composite_on_canvas: bool,
    effects_dir: Path | None,
    local_luts: Mapping[str, Path] | None,
    timeout_s: int,
) -> str:
    """Apply transform, visual filters, and optional luma matte to a still image via FFmpeg."""
    inputs: list[str] = ["-threads", "1", "-protocol_whitelist", "file", "-i", str(src)]
    graph_lines: list[str] = []

    tf_steps = build_clip_transform_filters(
        transform,
        canvas_w=canvas_w,
        canvas_h=canvas_h,
        fit=fit,
        bg_hex=bg_hex,
        is_video=False,
        transparent_pad=not composite_on_canvas or (transform is not None and not transform.is_identity()),
    )
    box_w, box_h = resolve_target_box(transform, canvas_w, canvas_h)
    cur = "st0"
    graph_lines.append(f"[0:v]{','.join(tf_steps)},format=rgba[{cur}]")

    if filters:
        flt_out = "st_flt"
        graph_lines.extend(
            build_filter_graph(
                filters,
                in_label=cur,
                out_label=flt_out,
                effects_dir=effects_dir,
                local_luts=local_luts,
                preserve_alpha=True,
            )
        )
        cur = flt_out

    if luma_matte_path is not None:
        inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(luma_matte_path)]
        matted = "st_mat"
        graph_lines.extend(
            build_luma_alphamerge_graph(
                cur,
                "1:v",
                matted,
                width=box_w,
                height=box_h,
                invert=luma_invert,
                feather_px=luma_feather_px,
            )
        )
        cur = matted

    if composite_on_canvas:
        bg_rgb = bg_hex.lstrip("#")[:6]
        x_expr, y_expr = overlay_position_expressions(transform)
        graph_lines.append(f"color=c=0x{bg_rgb}:s={canvas_w}x{canvas_h}:d=1,format=rgba[bg]")
        graph_lines.append(f"[bg][{cur}]overlay=x='{x_expr}':y='{y_expr}':format=auto,format=rgb24[out]")
        final_label = "out"
    else:
        final_label = cur

    graph_file = dest.with_suffix(".graph.txt")
    graph_file.write_text(";\n".join(graph_lines), encoding="utf-8")
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            *inputs,
            "-/filter_complex",
            str(graph_file),
            "-map",
            f"[{final_label}]",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-sws_flags",
            "accurate_rnd+bitexact",
            str(dest),
        ],
        timeout_s,
    )
    return _sha256_file(dest)


def _trim_video_source(
    src: Path,
    dest: Path,
    *,
    in_ms: int,
    duration_ms: int,
    width: int,
    height: int,
    fps: int,
    fit: str,
    bg_hex: str,
    timeout_s: int,
    transform: TransformSpec | None = None,
    filters: list[ClipFilterSpec] | None = None,
    luma_matte_path: Path | None = None,
    luma_invert: bool = False,
    luma_feather_px: int = 0,
    composite_on_canvas: bool = True,
    effects_dir: Path | None = None,
    local_luts: Mapping[str, Path] | None = None,
) -> str:
    """Deterministically slice `[in_ms, in_ms + duration_ms)` from a video file into a frame-0 segment."""
    frames = max(1, round(duration_ms * fps / 1000))
    has_fx = (transform is not None and not transform.is_identity()) or bool(filters) or luma_matte_path is not None
    if not has_fx:
        vf = (
            f"{_fit_filter(width, height, fit, bg_hex)},fps={fps},"
            "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
        )
        cmd = [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file",
            "-ss",
            f"{in_ms / 1000:.6f}",
            "-i",
            str(src),
            "-vf",
            vf,
            "-frames:v",
            str(frames),
            "-an",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-sws_flags",
            "accurate_rnd+bitexact",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            _DETERMINISTIC_X264,
            "-r",
            str(fps),
            str(dest),
        ]
        _run(cmd, timeout_s)
        return _sha256_file(dest)

    inputs: list[str] = [
        "-threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-ss",
        f"{in_ms / 1000:.6f}",
        "-i",
        str(src),
    ]
    graph_lines: list[str] = []
    tf_steps = build_clip_transform_filters(
        transform,
        canvas_w=width,
        canvas_h=height,
        fit=fit,
        bg_hex=bg_hex,
        is_video=True,
        transparent_pad=True,
    )
    box_w, box_h = resolve_target_box(transform, width, height)
    cur = "v0"
    graph_lines.append(f"[0:v]{','.join(tf_steps)},fps={fps},format=rgba[{cur}]")

    if filters:
        flt_out = "v_flt"
        graph_lines.extend(
            build_filter_graph(
                filters,
                in_label=cur,
                out_label=flt_out,
                effects_dir=effects_dir,
                local_luts=local_luts,
                preserve_alpha=True,
            )
        )
        cur = flt_out

    if luma_matte_path is not None:
        inputs += [
            "-threads",
            "1",
            "-protocol_whitelist",
            "file",
            "-loop",
            "1",
            "-framerate",
            str(fps),
            "-i",
            str(luma_matte_path),
        ]
        matted = "v_mat"
        graph_lines.extend(
            build_luma_alphamerge_graph(
                cur,
                "1:v",
                matted,
                width=box_w,
                height=box_h,
                invert=luma_invert,
                feather_px=luma_feather_px,
            )
        )
        cur = matted

    dur_s = duration_ms / 1000.0
    if composite_on_canvas:
        bg_rgb = bg_hex.lstrip("#")[:6]
        x_expr, y_expr = overlay_position_expressions(transform)
        graph_lines.append(f"color=c=0x{bg_rgb}:s={width}x{height}:r={fps}:d={dur_s:.6f},format=rgba[bg]")
        graph_lines.append(
            f"[bg][{cur}]overlay=x='{x_expr}':y='{y_expr}':shortest=1,"
            "format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[out]"
        )
        codec_args = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            _DETERMINISTIC_X264,
        ]
    else:
        # Preserve alpha channel for overlay video clips (e.g. rotated or luma-matted overlays) using qtrle;
        # opaque overlays stay yuv420p.
        needs_alpha = luma_matte_path is not None or (transform is not None and abs(transform.rotation) > 1e-6)
        if needs_alpha:
            graph_lines.append(f"[{cur}]format=rgba[out]")
            codec_args = ["-c:v", "qtrle", "-pix_fmt", "argb"]
        else:
            graph_lines.append(
                f"[{cur}]format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[out]"
            )
            codec_args = [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-x264-params",
                _DETERMINISTIC_X264,
            ]

    graph_file = dest.with_suffix(".graph.txt")
    graph_file.write_text(";\n".join(graph_lines), encoding="utf-8")
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            *inputs,
            "-/filter_complex",
            str(graph_file),
            "-map",
            "[out]",
            "-frames:v",
            str(frames),
            "-an",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-sws_flags",
            "accurate_rnd+bitexact",
            *codec_args,
            "-r",
            str(fps),
            str(dest),
        ],
        timeout_s,
    )
    return _sha256_file(dest)


def _trim_audio_source(
    src: Path,
    dest: Path,
    *,
    in_ms: int,
    duration_ms: int,
    sample_rate: int,
    channels: int,
    fade_in_ms: int = 0,
    fade_out_ms: int = 0,
    speed: float = 1.0,
    timeout_s: int = 60,
) -> str:
    cl = "mono" if channels == 1 else "stereo"
    start_s = in_ms / 1000
    source_span_s = (duration_ms * speed) / 1000
    end_s = start_s + source_span_s
    af_parts = [
        f"aresample={sample_rate}",
        f"aformat=sample_rates={sample_rate}:channel_layouts={cl}",
        f"atrim=start={start_s:.6f}:end={end_s:.6f}",
        "asetpts=PTS-STARTPTS",
    ]
    speed_af = build_speed_audio_filter(speed)
    if speed_af is not None:
        af_parts.append(speed_af)
    if fade_in_ms > 0:
        af_parts.append(f"afade=t=in:st=0:d={fade_in_ms / 1000:.6f}")
    if fade_out_ms > 0:
        st = max(0.0, (duration_ms - fade_out_ms) / 1000)
        af_parts.append(f"afade=t=out:st={st:.6f}:d={fade_out_ms / 1000:.6f}")
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src),
            "-vn",
            "-af",
            ",".join(af_parts),
            "-t",
            f"{duration_ms / 1000:.6f}",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            str(channels),
            str(dest),
        ],
        timeout_s,
    )
    return _sha256_file(dest)


def _has_audio_stream(path: Path) -> bool:
    try:
        info = probe(path)
    except Exception:
        return False
    return any(stream.get("codec_type") == "audio" for stream in info.get("streams", []))


def _apply_extra_overlays(
    base_mp4: Path,
    overlays: list[_OverlayItem],
    out_mp4: Path,
    *,
    fps: int,
    audio_sample_rate: int,
    audio_channels: int,
    timeout_s: int,
) -> Path:
    """Composite secondary visual, shape, luma-matted, and styled text overlays deterministically onto ``base_mp4``."""
    if not overlays:
        return base_mp4
    inputs: list[str] = ["-i", str(base_mp4)]
    filters: list[str] = []
    v_label = "0:v"
    next_in = 1
    for idx, item in enumerate(overlays):
        in_idx = next_in
        next_in += 1
        dur_s = max(0.001, (item.end_ms - item.start_ms) / 1000.0)
        needs_timed_loop = item.is_still and (item.transition_in is not None or item.transition_out is not None)
        if needs_timed_loop:
            inputs += [
                "-threads",
                "1",
                "-protocol_whitelist",
                "file",
                "-loop",
                "1",
                "-framerate",
                str(fps),
                "-t",
                f"{dur_s:.6f}",
                "-i",
                str(item.path),
            ]
        else:
            inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(item.path)]

        cur_label = f"{in_idx}:v"
        if item.luma_matte_path is not None and item.matte_w > 0 and item.matte_h > 0:
            matte_idx = next_in
            next_in += 1
            if needs_timed_loop or not item.is_still:
                inputs += [
                    "-threads",
                    "1",
                    "-protocol_whitelist",
                    "file",
                    "-loop",
                    "1",
                    "-framerate",
                    str(fps),
                    "-t",
                    f"{dur_s:.6f}",
                    "-i",
                    str(item.luma_matte_path),
                ]
            else:
                inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(item.luma_matte_path)]
            matted_label = f"ovm{idx}"
            filters.extend(
                build_luma_alphamerge_graph(
                    cur_label,
                    f"{matte_idx}:v",
                    matted_label,
                    width=item.matte_w,
                    height=item.matte_h,
                    invert=item.luma_invert,
                    feather_px=item.luma_feather_px,
                )
            )
            cur_label = matted_label

        ov_label = f"ov{idx}"
        if item.transition_in is not None or item.transition_out is not None:
            tr_filters, x_expr, y_expr = build_overlay_transition_graph(
                cur_label,
                ov_label,
                start_ms=item.start_ms,
                end_ms=item.end_ms,
                base_x_expr=item.x_expr,
                base_y_expr=item.y_expr,
                transition_in=item.transition_in,
                transition_out=item.transition_out,
                opacity=item.opacity,
            )
            filters.extend(tr_filters)
        else:
            if not item.is_still and item.start_ms > 0:
                pts_shift = f",setpts=PTS+{item.start_ms / 1000:.6f}/TB"
            else:
                pts_shift = ""
            if item.opacity < 1.0:
                filters.append(
                    f"[{cur_label}]format=rgba,colorchannelmixer=aa={item.opacity:.4f}{pts_shift}[{ov_label}]"
                )
            else:
                filters.append(f"[{cur_label}]format=rgba{pts_shift}[{ov_label}]")
            x_expr, y_expr = item.x_expr, item.y_expr

        nxt = f"vc{idx}"
        st, en = item.start_ms / 1000, item.end_ms / 1000
        eof_action = "repeat" if item.is_still and not needs_timed_loop else "pass"
        filters.append(
            f"[{v_label}][{ov_label}]overlay=x='{x_expr}':y='{y_expr}':eof_action={eof_action}:enable='gte(t,{st:.3f})*lt(t,{en:.3f})'[{nxt}]"
        )
        v_label = nxt
    graph = out_mp4.parent / "extra_overlays.txt"
    graph.write_text(";\n".join(filters))
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            *inputs,
            "-/filter_complex",
            str(graph),
            "-map",
            f"[{v_label}]",
            "-map",
            "0:a",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            *_BITEXACT_FLAGS,
            "-sws_flags",
            "accurate_rnd+bitexact",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            _DETERMINISTIC_X264,
            "-r",
            str(fps),
            "-c:a",
            "copy",
            "-ar",
            str(audio_sample_rate),
            "-ac",
            str(audio_channels),
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout_s,
    )
    return out_mp4


def _transcode_format(src_mp4: Path, dest: Path, fmt: str, *, fps: int, timeout_s: int) -> Path:
    if fmt == "mp4":
        if src_mp4 != dest:
            shutil.copyfile(src_mp4, dest)
        return dest
    if fmt == "mov":
        _run(
            [
                _ffmpeg(),
                "-hide_banner",
                "-y",
                "-threads",
                "1",
                "-i",
                str(src_mp4),
                "-c",
                "copy",
                *_BITEXACT_FLAGS,
                "-movflags",
                "+faststart",
                str(dest),
            ],
            timeout_s,
        )
        return dest
    if fmt == "webm":
        _run(
            [
                _ffmpeg(),
                "-hide_banner",
                "-y",
                "-threads",
                "1",
                "-i",
                str(src_mp4),
                *_BITEXACT_FLAGS,
                "-c:v",
                "libvpx-vp9",
                "-crf",
                "30",
                "-b:v",
                "0",
                "-row-mt",
                "0",
                "-r",
                str(fps),
                "-c:a",
                "libopus",
                "-b:a",
                "128k",
                str(dest),
            ],
            timeout_s,
        )
        return dest
    raise RenderError(f"unsupported output format {fmt!r}")


def render_spec_sync(
    spec: RenderSpec,
    out_path: Path,
    work_dir: Path,
    *,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    data_dir: Path | None = None,
    object_store: S3ObjectStore | None = None,
    local_files: dict[str, Path] | None = None,
    effects_dir: Path | None = None,
    local_luts: Mapping[str, Path] | None = None,
    settings: Settings | None = None,
    budget: CostBudget | None = None,
    provider_cache_dir: Path | None = None,
    provider_overrides: Mapping[Any, ProviderHandler] | None = None,
    timeout_s: int = 300,
    progress: Callable[[float, str], None] = lambda _f, _d: None,
) -> dict:
    """Adapt ``spec`` into ``Timeline`` (+ optional ``CreativeSpec`` overlay) and render deterministically.

    ``local_files`` is an internal helper for unit/integration tests without Postgres,
    mapping an upload UUID string or asset name to a local file path. Production API
    calls always pass ``db`` and ``tenant_id`` and leave ``local_files=None``.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    asset_root = work_dir / "assets"
    asset_root.mkdir(parents=True, exist_ok=True)

    w, h, fps = spec.output.width, spec.output.height, spec.output.fps
    total_ms = spec.effective_duration_ms()
    sr, ch = spec.output.audio_sample_rate, spec.output.audio_channels

    assets: dict[str, Asset] = {}
    items: list = []
    extra_overlays: list[_OverlayItem] = []

    cfg = settings if settings is not None else get_settings()
    resolved_cache_dir = (
        provider_cache_dir
        if provider_cache_dir is not None
        else ((data_dir / "provider-cache") if data_dir is not None else (work_dir / "provider-cache"))
    )
    shared_budget = budget
    if shared_budget is None and any(getattr(c, "provider", None) is not None for t in spec.tracks for c in t.clips):
        cap = max(float(cfg.replicate_max_usd_per_job), float(cfg.openrouter_image_max_usd_per_job), 1.0)
        shared_budget = CostBudget.for_job(
            cfg,
            cap,
            tenant_id=tenant_id,
            job_id=job_id,
            provider="render_spec",
            model="inline",
        )

    def materialize_clip(clip: Any, stem: str, box_w: int, box_h: int):
        return materialize_provider_clip(
            clip.provider,
            clip_kind=clip.kind,
            dest_dir=asset_root,
            dest_stem=stem,
            width=box_w,
            height=box_h,
            duration_ms=clip.effective_duration_ms,
            seed=spec.seed,
            tenant_id=tenant_id,
            job_id=job_id,
            settings=cfg,
            budget=shared_budget,
            cache_dir=resolved_cache_dir,
            provider_overrides=provider_overrides,
        )

    def ensure_bg_asset() -> str:
        bg_id = "canvas_bg"
        if bg_id not in assets:
            bg_path = asset_root / "canvas_bg.png"
            digest = _write_solid_png(bg_path, w, h, spec.output.background)
            assets[bg_id] = Asset(
                id=bg_id,
                kind="image",
                path=bg_path.name,
                sha256=digest,
                provenance=Provenance(source="procedural", license="generated"),
            )
        return bg_id

    def resolve_media(
        upload_id: uuid.UUID | None, asset_name: str | None, expected_sha: str | None
    ) -> tuple[Path, str, str]:
        if upload_id is not None:
            key = str(upload_id)
            if local_files is not None and key in local_files:
                src = local_files[key]
                dest = asset_root / f"local_{upload_id.hex}{src.suffix or '.bin'}"
                digest = _copy_safe_file(src, dest, expected_sha256=expected_sha)
                return dest, digest, "upload"
            if db is None or tenant_id is None or data_dir is None:
                raise RenderError("upload resolution requires an authenticated tenant database session")
            dest, _row, digest = _stage_upload(
                db, tenant_id, data_dir, upload_id, asset_root, expected_sha256=expected_sha, object_store=object_store
            )
            return dest, digest, "upload"
        if asset_name is not None:
            if local_files is not None and asset_name in local_files:
                src = local_files[asset_name]
                dest = asset_root / f"local_asset_{asset_name}"
                digest = _copy_safe_file(src, dest, expected_sha256=expected_sha)
                return dest, digest, "tenant-library"
            if tenant_id is None or data_dir is None:
                raise RenderError("tenant asset resolution requires tenant context")
            dest, digest = _stage_tenant_asset(
                tenant_id, data_dir, asset_name, asset_root, expected_sha256=expected_sha
            )
            return dest, digest, "tenant-library"
        raise RenderError("clip has no renderable local media source")

    # Collect standalone luma track clips so they can mask targeted or underlying clips.
    luma_by_target: dict[str, LumaClipSpec] = {}
    luma_untargeted: list[tuple[int, LumaClipSpec]] = []
    for track in spec.tracks:
        if track.kind == "luma" and not track.muted:
            for lclip in track.clips:
                assert isinstance(lclip, LumaClipSpec)
                if lclip.target_clip_id is not None:
                    luma_by_target[lclip.target_clip_id] = lclip
                else:
                    luma_untargeted.append((track.z_index, lclip))

    def resolve_luma_for_clip(
        clip: Any,
        track_z: int,
        box_w: int,
        box_h: int,
        tag: str,
    ) -> tuple[Path | None, bool, int]:
        matte: LumaMatteSpec | None = getattr(clip, "luma_matte", None)
        if matte is None and getattr(clip, "id", None) is not None and clip.id in luma_by_target:
            lc = luma_by_target[clip.id]
            matte = LumaMatteSpec(
                upload_id=lc.upload_id,
                sha256=lc.sha256,
                gradient=lc.gradient,
                shape=lc.shape,
                invert=lc.invert,
                feather_px=lc.feather_px,
            )
        if matte is None:
            for lz, lc in luma_untargeted:
                if lz >= track_z and lc.start_ms < clip.end_ms and lc.end_ms > clip.start_ms:
                    matte = LumaMatteSpec(
                        upload_id=lc.upload_id,
                        sha256=lc.sha256,
                        gradient=lc.gradient,
                        shape=lc.shape,
                        invert=lc.invert,
                        feather_px=lc.feather_px,
                    )
                    break
        if matte is None:
            return None, False, 0
        if matte.upload_id is not None:
            m_path, _, _ = resolve_media(matte.upload_id, None, matte.sha256)
            return m_path, matte.invert, matte.feather_px
        matte_png = asset_root / f"luma_{tag}.png"
        _render_lavfi_png(build_luma_matte_source_filter(matte, box_w, box_h), matte_png, timeout_s=timeout_s)
        # Procedural source filter already applied invert and feather_px.
        return matte_png, False, 0

    def render_shape_clip_png(clip: ShapeClipSpec, tag: str) -> Path:
        sw = clip.width or (clip.transform.width if clip.transform and clip.transform.width else w)
        sh = clip.height or (clip.transform.height if clip.transform and clip.transform.height else h)
        raw_png = asset_root / f"shape_raw_{tag}.png"
        graph = build_shape_filter_graph(
            shape=clip.shape,
            width=sw,
            height=sh,
            fill_color=clip.fill_color,
            stroke_color=clip.stroke_color,
            stroke_width=clip.stroke_width,
            corner_radius=clip.corner_radius,
            line_start=clip.line_start,
            line_end=clip.line_end,
            line_width=clip.line_width,
        )
        _render_lavfi_png(graph, raw_png, timeout_s=timeout_s)
        return raw_png

    # Separate tracks by role, ordering visual tracks by z_index ascending.
    visual_tracks = sorted(
        [(ti, t) for ti, t in enumerate(spec.tracks) if t.kind in ("video", "image")],
        key=lambda pair: (pair[1].z_index, pair[0]),
    )
    primary_visual_clips: list[VisualClip] = []
    clip_counter = 0

    if visual_tracks:
        primary_ti, primary_track = visual_tracks[0]
        ordered_clips = sorted(enumerate(primary_track.clips), key=lambda pair: pair[1].start_ms)
        cursor = 0
        for ci, clip in ordered_clips:
            if clip.start_ms > cursor:
                primary_visual_clips.append(
                    VisualClip(
                        asset_id=ensure_bg_asset(), start_ms=cursor, duration_ms=clip.start_ms - cursor, motion="none"
                    )
                )
                cursor = clip.start_ms
            dur = clip.effective_duration_ms
            clip_counter += 1
            aid = f"v_{primary_ti}_{ci}_{clip_counter}"
            combined_filters = [*primary_track.filters, *getattr(clip, "filters", ())]
            clip_tf: TransformSpec | None = getattr(clip, "transform", None)
            has_tf = clip_tf is not None and not clip_tf.is_identity()
            box_w, box_h = resolve_target_box(clip_tf, w, h)
            matte_path, matte_inv, matte_feather = resolve_luma_for_clip(clip, primary_track.z_index, box_w, box_h, aid)
            has_fx = has_tf or bool(combined_filters) or matte_path is not None

            if isinstance(clip, ImageClipSpec):
                if clip.provider is not None:
                    mat = materialize_clip(clip, f"{aid}_prov", box_w, box_h)
                    img_path = mat.path
                    digest = mat.sha256
                    prov = mat.provenance
                elif clip.solid_color is not None:
                    img_path = asset_root / f"{aid}.png"
                    digest = _write_solid_png(img_path, w, h, clip.solid_color)
                    prov = Provenance(source="procedural", license="generated")
                else:
                    src_path, digest, source_name = resolve_media(clip.upload_id, None, clip.sha256)
                    img_path = src_path
                    prov = Provenance(
                        source=source_name,
                        license="user",
                        upload_id=str(clip.upload_id) if clip.upload_id else None,
                    )
                if has_fx:
                    fx_png = asset_root / f"{aid}_fx.png"
                    digest = _prepare_still_clip(
                        img_path,
                        fx_png,
                        canvas_w=w,
                        canvas_h=h,
                        fit=clip.fit,
                        bg_hex=spec.output.background,
                        transform=clip_tf,
                        filters=combined_filters,
                        luma_matte_path=matte_path,
                        luma_invert=matte_inv,
                        luma_feather_px=matte_feather,
                        composite_on_canvas=True,
                        effects_dir=effects_dir,
                        local_luts=local_luts,
                        timeout_s=timeout_s,
                    )
                    img_path = fx_png
                elif clip.solid_color is None and clip.fit != "cover":
                    fitted = asset_root / f"{aid}_fit.png"
                    _run(
                        [
                            _ffmpeg(),
                            "-hide_banner",
                            "-y",
                            "-threads",
                            "1",
                            "-i",
                            str(img_path),
                            "-vf",
                            _fit_filter(w, h, clip.fit, spec.output.background),
                            "-frames:v",
                            "1",
                            "-fflags",
                            "+bitexact",
                            "-flags:v",
                            "+bitexact",
                            "-map_metadata",
                            "-1",
                            str(fitted),
                        ],
                        timeout_s,
                    )
                    img_path = fitted
                    digest = _sha256_file(fitted)
                assets[aid] = Asset(id=aid, kind="image", path=img_path.name, sha256=digest, provenance=prov)
                primary_visual_clips.append(
                    VisualClip(asset_id=aid, start_ms=clip.start_ms, duration_ms=dur, motion=clip.motion)
                )
            elif isinstance(clip, ShapeClipSpec):
                raw_shape = render_shape_clip_png(clip, aid)
                shape_box_w, shape_box_h = resolve_target_box(
                    clip_tf, w, h, default_w=clip.width or w, default_h=clip.height or h
                )
                s_matte, s_inv, s_feather = resolve_luma_for_clip(
                    clip, primary_track.z_index, shape_box_w, shape_box_h, aid
                )
                fx_png = asset_root / f"{aid}_shape.png"
                shape_tf = (
                    clip_tf if clip_tf is not None else TransformSpec(width=clip.width or w, height=clip.height or h)
                )
                digest = _prepare_still_clip(
                    raw_shape,
                    fx_png,
                    canvas_w=w,
                    canvas_h=h,
                    fit="fill",
                    bg_hex=spec.output.background,
                    transform=shape_tf,
                    filters=combined_filters,
                    luma_matte_path=s_matte,
                    luma_invert=s_inv,
                    luma_feather_px=s_feather,
                    composite_on_canvas=True,
                    effects_dir=effects_dir,
                    local_luts=local_luts,
                    timeout_s=timeout_s,
                )
                prov = Provenance(source="procedural", license="generated")
                assets[aid] = Asset(id=aid, kind="image", path=fx_png.name, sha256=digest, provenance=prov)
                primary_visual_clips.append(
                    VisualClip(asset_id=aid, start_ms=clip.start_ms, duration_ms=dur, motion="none")
                )
            elif isinstance(clip, VideoClipSpec):
                if clip.provider is not None:
                    mat = materialize_clip(clip, f"{aid}_prov", box_w, box_h)
                    src_path = mat.path
                    digest = mat.sha256
                    prov = mat.provenance
                else:
                    src_path, digest, source_name = resolve_media(clip.upload_id, clip.asset_name, clip.sha256)
                    prov = Provenance(
                        source=source_name,
                        license="user",
                        upload_id=str(clip.upload_id) if clip.upload_id else None,
                    )
                vid_path = src_path
                if clip.in_ms > 0 or clip.fit != "cover" or has_fx:
                    trimmed = asset_root / f"{aid}_trim.mp4"
                    digest = _trim_video_source(
                        src_path,
                        trimmed,
                        in_ms=clip.in_ms,
                        duration_ms=dur,
                        width=w,
                        height=h,
                        fps=fps,
                        fit=clip.fit,
                        bg_hex=spec.output.background,
                        timeout_s=timeout_s,
                        transform=clip_tf,
                        filters=combined_filters or None,
                        luma_matte_path=matte_path,
                        luma_invert=matte_inv,
                        luma_feather_px=matte_feather,
                        composite_on_canvas=True,
                        effects_dir=effects_dir,
                        local_luts=local_luts,
                    )
                    vid_path = trimmed
                assets[aid] = Asset(id=aid, kind="video", path=vid_path.name, sha256=digest, provenance=prov)
                primary_visual_clips.append(
                    VisualClip(asset_id=aid, start_ms=clip.start_ms, duration_ms=dur, motion=clip.motion)
                )
                # Extract embedded audio from video clip unless muted.
                if not primary_track.muted and not clip.muted and _has_audio_stream(src_path):
                    vaid = f"va_{primary_ti}_{ci}_{clip_counter}"
                    wav_path = asset_root / f"{vaid}.wav"
                    clip_speed = clip_tf.speed if clip_tf is not None else 1.0
                    wav_digest = _trim_audio_source(
                        src_path,
                        wav_path,
                        in_ms=clip.in_ms,
                        duration_ms=dur,
                        sample_rate=sr,
                        channels=ch,
                        speed=clip_speed,
                        timeout_s=timeout_s,
                    )
                    assets[vaid] = Asset(id=vaid, kind="audio", path=wav_path.name, sha256=wav_digest, provenance=prov)
                    items.append(
                        AudioClip(asset_id=vaid, start_ms=clip.start_ms, duration_ms=dur, gain_db=clip.volume_db)
                    )
            cursor = clip.end_ms
        if cursor < total_ms:
            primary_visual_clips.append(
                VisualClip(asset_id=ensure_bg_asset(), start_ms=cursor, duration_ms=total_ms - cursor, motion="none")
            )
    else:
        primary_visual_clips.append(
            VisualClip(asset_id=ensure_bg_asset(), start_ms=0, duration_ms=total_ms, motion="none")
        )

    items.extend(primary_visual_clips)

    # Secondary visual tracks + shape tracks (ordered by z_index ascending) become deterministic overlays.
    overlay_tracks = sorted(
        [
            *visual_tracks[1:],
            *[(ti, t) for ti, t in enumerate(spec.tracks) if t.kind == "shape" and not t.muted],
        ],
        key=lambda pair: (pair[1].z_index, pair[0]),
    )
    for sec_ti, sec_track in overlay_tracks:
        for ci, clip in enumerate(sec_track.clips):
            dur = clip.effective_duration_ms
            clip_counter += 1
            ov_tag = f"ov_{sec_ti}_{ci}_{clip_counter}"
            ov_base = asset_root / ov_tag
            combined_filters = [*sec_track.filters, *getattr(clip, "filters", ())]
            clip_tf = getattr(clip, "transform", None)
            x_expr, y_expr = overlay_position_expressions(clip_tf)
            tr_in = getattr(clip, "transition_in", None)
            tr_out = getattr(clip, "transition_out", None)

            if isinstance(clip, ImageClipSpec):
                box_w, box_h = resolve_target_box(clip_tf, w, h)
                matte_path, matte_inv, matte_feather = resolve_luma_for_clip(
                    clip, sec_track.z_index, box_w, box_h, ov_tag
                )
                if clip.provider is not None:
                    mat = materialize_clip(clip, f"{ov_tag}_prov", box_w, box_h)
                    src_img = mat.path
                    assets[ov_tag] = Asset(
                        id=ov_tag, kind="image", path=mat.path.name, sha256=mat.sha256, provenance=mat.provenance
                    )
                elif clip.solid_color is not None:
                    src_img = asset_root / f"{ov_tag}_solid.png"
                    _write_solid_png(src_img, box_w, box_h, clip.solid_color)
                else:
                    src_img, _, _ = resolve_media(clip.upload_id, None, clip.sha256)
                ov_png = ov_base.with_suffix(".png")
                _prepare_still_clip(
                    src_img,
                    ov_png,
                    canvas_w=w,
                    canvas_h=h,
                    fit=clip.fit,
                    bg_hex=spec.output.background,
                    transform=clip_tf,
                    filters=combined_filters,
                    luma_matte_path=matte_path,
                    luma_invert=matte_inv,
                    luma_feather_px=matte_feather,
                    composite_on_canvas=False,
                    effects_dir=effects_dir,
                    local_luts=local_luts,
                    timeout_s=timeout_s,
                )
                extra_overlays.append(
                    _OverlayItem(
                        path=ov_png,
                        start_ms=clip.start_ms,
                        end_ms=clip.end_ms,
                        x_expr=x_expr,
                        y_expr=y_expr,
                        opacity=clip.opacity,
                        is_still=True,
                        transition_in=tr_in,
                        transition_out=tr_out,
                    )
                )
            elif isinstance(clip, ShapeClipSpec):
                raw_shape = render_shape_clip_png(clip, ov_tag)
                shape_w = clip.width or (clip_tf.width if clip_tf and clip_tf.width else w)
                shape_h = clip.height or (clip_tf.height if clip_tf and clip_tf.height else h)
                box_w, box_h = resolve_target_box(clip_tf, w, h, default_w=shape_w, default_h=shape_h)
                matte_path, matte_inv, matte_feather = resolve_luma_for_clip(
                    clip, sec_track.z_index, box_w, box_h, ov_tag
                )
                shape_tf = (
                    clip_tf.model_copy(
                        update={
                            "width": clip_tf.width if clip_tf.width is not None else shape_w,
                            "height": clip_tf.height if clip_tf.height is not None else shape_h,
                        }
                    )
                    if clip_tf is not None
                    else TransformSpec(width=shape_w, height=shape_h)
                )
                ov_png = ov_base.with_suffix(".png")
                _prepare_still_clip(
                    raw_shape,
                    ov_png,
                    canvas_w=w,
                    canvas_h=h,
                    fit="fill",
                    bg_hex=spec.output.background,
                    transform=shape_tf,
                    filters=combined_filters,
                    luma_matte_path=matte_path,
                    luma_invert=matte_inv,
                    luma_feather_px=matte_feather,
                    composite_on_canvas=False,
                    effects_dir=effects_dir,
                    local_luts=local_luts,
                    timeout_s=timeout_s,
                )
                extra_overlays.append(
                    _OverlayItem(
                        path=ov_png,
                        start_ms=clip.start_ms,
                        end_ms=clip.end_ms,
                        x_expr=x_expr,
                        y_expr=y_expr,
                        opacity=clip.opacity,
                        is_still=True,
                        transition_in=tr_in,
                        transition_out=tr_out,
                    )
                )
            elif isinstance(clip, VideoClipSpec):
                box_w, box_h = resolve_target_box(clip_tf, w, h)
                if clip.provider is not None:
                    mat = materialize_clip(clip, f"{ov_tag}_prov", box_w, box_h)
                    src_path = mat.path
                    assets[ov_tag] = Asset(
                        id=ov_tag, kind="video", path=mat.path.name, sha256=mat.sha256, provenance=mat.provenance
                    )
                else:
                    src_path, _, _ = resolve_media(clip.upload_id, clip.asset_name, clip.sha256)
                matte_path, matte_inv, matte_feather = resolve_luma_for_clip(
                    clip, sec_track.z_index, box_w, box_h, ov_tag
                )
                needs_alpha = matte_path is not None or (clip_tf is not None and abs(clip_tf.rotation) > 1e-6)
                ov_vid = ov_base.with_suffix(".mov" if needs_alpha else ".mp4")
                _trim_video_source(
                    src_path,
                    ov_vid,
                    in_ms=clip.in_ms,
                    duration_ms=dur,
                    width=w,
                    height=h,
                    fps=fps,
                    fit=clip.fit,
                    bg_hex=spec.output.background,
                    timeout_s=timeout_s,
                    transform=clip_tf,
                    filters=combined_filters or None,
                    luma_matte_path=matte_path,
                    luma_invert=matte_inv,
                    luma_feather_px=matte_feather,
                    composite_on_canvas=False,
                    effects_dir=effects_dir,
                    local_luts=local_luts,
                )
                extra_overlays.append(
                    _OverlayItem(
                        path=ov_vid,
                        start_ms=clip.start_ms,
                        end_ms=clip.end_ms,
                        x_expr=x_expr,
                        y_expr=y_expr,
                        opacity=clip.opacity,
                        is_still=False,
                        transition_in=tr_in,
                        transition_out=tr_out,
                    )
                )

    # Audio, caption, text, and motion tracks.
    motion_clips: list[MotionClipSpec] = []
    for ti, track in enumerate(spec.tracks):
        if track.kind == "audio" and not track.muted:
            for ci, clip in enumerate(track.clips):
                assert isinstance(clip, AudioClipSpec)
                dur = clip.effective_duration_ms
                clip_counter += 1
                aid = f"a_{ti}_{ci}_{clip_counter}"
                wav_path = asset_root / f"{aid}.wav"
                if clip.provider is not None:
                    mat = materialize_clip(clip, f"{aid}_prov", w, h)
                    digest = _trim_audio_source(
                        mat.path,
                        wav_path,
                        in_ms=clip.in_ms,
                        duration_ms=dur,
                        sample_rate=sr,
                        channels=ch,
                        fade_in_ms=clip.fade_in_ms,
                        fade_out_ms=clip.fade_out_ms,
                        speed=clip.speed,
                        timeout_s=timeout_s,
                    )
                    prov = mat.provenance
                elif clip.tone_hz is not None or clip.silence:
                    digest = _generate_audio_wav(
                        wav_path,
                        duration_ms=dur,
                        sample_rate=sr,
                        channels=ch,
                        tone_hz=clip.tone_hz,
                        fade_in_ms=clip.fade_in_ms,
                        fade_out_ms=clip.fade_out_ms,
                        timeout_s=timeout_s,
                    )
                    prov = Provenance(source="procedural", license="generated")
                else:
                    src_path, _, source_name = resolve_media(clip.upload_id, None, clip.sha256)
                    digest = _trim_audio_source(
                        src_path,
                        wav_path,
                        in_ms=clip.in_ms,
                        duration_ms=dur,
                        sample_rate=sr,
                        channels=ch,
                        fade_in_ms=clip.fade_in_ms,
                        fade_out_ms=clip.fade_out_ms,
                        speed=clip.speed,
                        timeout_s=timeout_s,
                    )
                    prov = Provenance(
                        source=source_name,
                        license="user",
                        upload_id=str(clip.upload_id) if clip.upload_id else None,
                    )
                assets[aid] = Asset(id=aid, kind="audio", path=wav_path.name, sha256=digest, provenance=prov)
                items.append(AudioClip(asset_id=aid, start_ms=clip.start_ms, duration_ms=dur, gain_db=clip.gain_db))
        elif track.kind == "caption":
            for clip in track.clips:
                assert isinstance(clip, CaptionClipSpec)
                items.append(
                    Caption(
                        text=clip.text,
                        start_ms=clip.start_ms,
                        duration_ms=clip.effective_duration_ms,
                        words=clip.words,
                    )
                )
        elif track.kind == "text":
            for ci, clip in enumerate(track.clips):
                assert isinstance(clip, TextClipSpec)
                combined_filters = [*track.filters, *clip.filters]
                has_overlay_fx = (
                    clip.style is not None
                    or clip.transform is not None
                    or clip.opacity < 1.0
                    or bool(combined_filters)
                    or clip.transition_in is not None
                    or clip.transition_out is not None
                )
                if has_overlay_fx:
                    txt_png = asset_root / f"text_{ti}_{ci}.png"
                    ci_img = render_caption_png(clip.text, clip.style or CaptionStyle(), w, h, txt_png)
                    out_png = ci_img.path
                    if clip.transform is not None:
                        with Image.open(ci_img.path) as im_sz:
                            tw, th = im_sz.size
                        txt_tf = clip.transform.model_copy(
                            update={
                                "width": clip.transform.width if clip.transform.width is not None else tw,
                                "height": clip.transform.height if clip.transform.height is not None else th,
                            }
                        )
                        out_png = asset_root / f"text_{ti}_{ci}_fx.png"
                        _prepare_still_clip(
                            ci_img.path,
                            out_png,
                            canvas_w=w,
                            canvas_h=h,
                            fit="fill",
                            bg_hex=spec.output.background,
                            transform=txt_tf,
                            filters=combined_filters,
                            luma_matte_path=None,
                            luma_invert=False,
                            luma_feather_px=0,
                            composite_on_canvas=False,
                            effects_dir=effects_dir,
                            local_luts=local_luts,
                            timeout_s=timeout_s,
                        )
                        x_expr, y_expr = overlay_position_expressions(clip.transform)
                    else:
                        if combined_filters:
                            with Image.open(ci_img.path) as im_sz:
                                tw, th = im_sz.size
                            out_png = asset_root / f"text_{ti}_{ci}_fx.png"
                            _prepare_still_clip(
                                ci_img.path,
                                out_png,
                                canvas_w=w,
                                canvas_h=h,
                                fit="fill",
                                bg_hex=spec.output.background,
                                transform=TransformSpec(width=tw, height=th),
                                filters=combined_filters,
                                luma_matte_path=None,
                                luma_invert=False,
                                luma_feather_px=0,
                                composite_on_canvas=False,
                                effects_dir=effects_dir,
                                local_luts=local_luts,
                                timeout_s=timeout_s,
                            )
                        x_expr, y_expr = str(ci_img.x), str(ci_img.y)
                    extra_overlays.append(
                        _OverlayItem(
                            path=out_png,
                            start_ms=clip.start_ms,
                            end_ms=clip.end_ms,
                            x_expr=x_expr,
                            y_expr=y_expr,
                            opacity=clip.opacity,
                            is_still=True,
                            transition_in=clip.transition_in,
                            transition_out=clip.transition_out,
                        )
                    )
                else:
                    items.append(
                        Card(
                            role=clip.role,
                            heading=clip.text[:80],
                            lines=clip.lines,
                            footer=clip.footer,
                            start_ms=clip.start_ms,
                            duration_ms=clip.effective_duration_ms,
                        )
                    )
        elif track.kind == "motion":
            for clip in track.clips:
                assert isinstance(clip, MotionClipSpec)
                motion_clips.append(clip)

    # Transitions that sit on primary visual clip boundaries map directly to CutFx.
    visual_starts = {vc.start_ms for vc in primary_visual_clips[1:]}
    cuts = [
        CutFx(at_ms=tr.at_ms, name=tr.name, duration_ms=tr.duration_ms)
        for tr in spec.transitions
        if tr.at_ms in visual_starts
    ]

    tl = Timeline(
        width=w,
        height=h,
        fps=fps,
        duration_ms=total_ms,
        assets=list(assets.values()),
        items=items,
        caption_style=spec.caption_style or CaptionStyle(),
        cuts=cuts,
        caption_preset=spec.caption_preset,
    )
    (work_dir / "timeline.json").write_text(tl.model_dump_json(indent=2), encoding="utf-8")

    # Adapt motion clips via CreativeSpec -> compile_scene -> render_scene -> creative_overlay.
    creative_overlay: Path | None = None
    if motion_clips:
        creative, combined_vars = build_combined_motion_spec(spec, motion_clips)
        pins = image_refs(creative)
        resolved_images: dict[str, bytes] = {}
        for asset_id_str, digest in pins.items():
            img_path, _, _ = resolve_media(uuid.UUID(asset_id_str), None, digest)
            resolved_images[asset_id_str] = img_path.read_bytes()
        try:
            scene = compile_scene(
                creative,
                combined_vars,
                resolved_images=resolved_images or None,
                transparent_motion=True,
            )
            overlay_mov = asset_root / "motion_overlay.mov"
            render_scene(scene, overlay_mov, timeout_s=timeout_s)
            creative_overlay = overlay_mov
        except (ValueError, GraphicsRenderError) as exc:
            raise RenderError(f"motion clip rendering failed: {exc}") from exc

    base_mp4 = work_dir / "composited.mp4"
    render(
        tl,
        asset_root,
        work_dir / "ffmpeg",
        base_mp4,
        timeout_s=timeout_s,
        progress=progress,
        creative_overlay=creative_overlay,
        deterministic=True,
        audio_sample_rate=sr,
        audio_channels=ch,
    )

    final_mp4 = (
        _apply_extra_overlays(
            base_mp4,
            extra_overlays,
            work_dir / "composited_overlaid.mp4",
            fps=fps,
            audio_sample_rate=sr,
            audio_channels=ch,
            timeout_s=timeout_s,
        )
        if extra_overlays
        else base_mp4
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    _transcode_format(final_mp4, out_path, spec.output.format, fps=fps, timeout_s=timeout_s)

    if spec.output.format == "mp4":
        verified = verify_output(out_path, tl)
    else:
        info = probe(out_path)
        verified = {
            "width": w,
            "height": h,
            "duration_ms": round(float(info["format"]["duration"]) * 1000),
            "size_bytes": out_path.stat().st_size,
        }

    return {
        **verified,
        "format": spec.output.format,
        "fps": fps,
        "seed": spec.seed,
        "sha256": _sha256_file(out_path),
        "timeline_path": str(work_dir / "timeline.json"),
    }


def extract_frame_png(video_path: Path, t: float, *, timeout_s: int = 30) -> bytes:
    """Extract one deterministic PNG frame at timestamp ``t`` (seconds) from a rendered video."""
    try:
        proc = run_bounded(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file",
                "-ss",
                f"{max(0.0, t):.6f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-fflags",
                "+bitexact",
                "-flags:v",
                "+bitexact",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "pipe:1",
            ],
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"preview frame extraction timed out after {timeout_s}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"preview frame {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if proc.returncode != 0 or not proc.stdout:
        raise RenderError(proc.stderr.decode(errors="replace")[-1000:] or "could not extract preview frame")
    return proc.stdout


def render_preview_frame_png(
    spec: RenderSpec,
    t: float,
    *,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    data_dir: Path | None = None,
    object_store: S3ObjectStore | None = None,
    timeout_s: int = 60,
) -> bytes:
    """Render a deterministic single-frame preview PNG at timestamp ``t`` (seconds) directly from ``spec``."""
    w, h = spec.output.width, spec.output.height
    t_ms = round(max(0.0, t) * 1000)
    canvas = Image.new("RGBA", (w, h), _hex_rgba(spec.output.background))

    with tempfile.TemporaryDirectory(prefix="render-frame-") as tmp:
        tmp_dir = Path(tmp)
        visual_tracks = sorted(
            [(ti, tr) for ti, tr in enumerate(spec.tracks) if tr.kind in ("video", "image")],
            key=lambda pair: (pair[1].z_index, pair[0]),
        )
        for _ti, track in visual_tracks:
            for clip in track.clips:
                if not (
                    clip.start_ms <= t_ms < clip.end_ms
                    or (t_ms == clip.end_ms and t_ms == spec.effective_duration_ms())
                ):
                    continue
                layer_img: Image.Image | None = None
                if isinstance(clip, ImageClipSpec):
                    if clip.solid_color is not None:
                        layer_img = Image.new("RGBA", (w, h), _hex_rgba(clip.solid_color))
                    elif (
                        clip.upload_id is not None and db is not None and tenant_id is not None and data_dir is not None
                    ):
                        staged, _, _ = _stage_upload(
                            db,
                            tenant_id,
                            data_dir,
                            clip.upload_id,
                            tmp_dir,
                            expected_sha256=clip.sha256,
                            object_store=object_store,
                        )
                        with Image.open(staged) as src_im:
                            layer_img = src_im.convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
                elif isinstance(clip, VideoClipSpec):
                    src_path: Path | None = None
                    if clip.upload_id is not None and db is not None and tenant_id is not None and data_dir is not None:
                        src_path, _, _ = _stage_upload(
                            db,
                            tenant_id,
                            data_dir,
                            clip.upload_id,
                            tmp_dir,
                            expected_sha256=clip.sha256,
                            object_store=object_store,
                        )
                    elif clip.asset_name is not None and tenant_id is not None and data_dir is not None:
                        src_path, _ = _stage_tenant_asset(
                            tenant_id, data_dir, clip.asset_name, tmp_dir, expected_sha256=clip.sha256
                        )
                    if src_path is not None:
                        src_t = (clip.in_ms + max(0, t_ms - clip.start_ms)) / 1000
                        frame_bytes = extract_frame_png(src_path, src_t, timeout_s=timeout_s)
                        with Image.open(io.BytesIO(frame_bytes)) as src_im:
                            layer_img = src_im.convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
                if layer_img is not None:
                    if clip.opacity < 1.0:
                        factor = clip.opacity
                        alpha = layer_img.getchannel("A").point(lambda p, f=factor: round(p * f))
                        layer_img.putalpha(alpha)
                    canvas = Image.alpha_composite(canvas, layer_img)

        cap_style = spec.caption_style or CaptionStyle()
        for ti, track in enumerate(spec.tracks):
            if track.kind == "caption":
                for ci, clip in enumerate(track.clips):
                    assert isinstance(clip, CaptionClipSpec)
                    if clip.start_ms <= t_ms < clip.end_ms:
                        ci_img = render_caption_png(clip.text, cap_style, w, h, tmp_dir / f"cap_{ti}_{ci}.png")
                        with Image.open(ci_img.path) as ov:
                            canvas.alpha_composite(ov.convert("RGBA"), (ci_img.x, ci_img.y))
            elif track.kind == "text":
                for ci, clip in enumerate(track.clips):
                    assert isinstance(clip, TextClipSpec)
                    if clip.start_ms <= t_ms < clip.end_ms:
                        if clip.style is not None:
                            ci_img = render_caption_png(clip.text, clip.style, w, h, tmp_dir / f"txt_{ti}_{ci}.png")
                        else:
                            card = Card(
                                role=clip.role,
                                heading=clip.text[:80],
                                lines=clip.lines,
                                footer=clip.footer,
                                start_ms=clip.start_ms,
                                duration_ms=clip.effective_duration_ms,
                            )
                            ci_img = render_card_png(card, w, h, tmp_dir / f"card_{ti}_{ci}.png")
                        with Image.open(ci_img.path) as ov:
                            canvas.alpha_composite(ov.convert("RGBA"), (ci_img.x, ci_img.y))

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", compress_level=6)
        return buf.getvalue()


def run(ctx: Context) -> dict:
    """Execute a queued declarative timeline render job on the fenced Studio worker."""
    ctx.stage("validate", 0.02, "validating render specification")
    raw_spec = ctx.options.get("spec")
    if not isinstance(raw_spec, dict):
        raise RenderError("missing render spec in job options")
    spec = RenderSpec.model_validate(raw_spec)
    duration_ms = spec.effective_duration_ms()
    reservation_ms = max(1, duration_ms)
    if duration_ms > ctx.max_output_ms or reservation_ms != ctx.options.get(RESERVED_RENDER_MS):
        raise RenderError("render no longer fits the reserved duration")

    file_name = OUTPUT_FILES[spec.output.format]
    output = ctx.dir / file_name
    work = ctx.dir / "work"
    store = from_settings(ctx.settings) if ctx.settings.storage_backend == "s3" else None

    ctx.stage("render", 0.1, "compositing multi-track timeline")
    with session_scope() as db:
        summary = render_spec_sync(
            spec,
            output,
            work,
            db=db,
            tenant_id=ctx.job.tenant_id,
            job_id=ctx.job.id,
            data_dir=ctx.settings.data_dir,
            object_store=store,
            effects_dir=ctx.settings.effects_dir,
            settings=ctx.settings,
            timeout_s=ctx.timeout,
            progress=lambda f, d: ctx.on_progress(0.1 + 0.8 * f, d),
        )

    ctx.stage("publish", 0.95, "saving verified output")
    charges = [meter.charge("renders", 1)]
    result = {
        "kind": TIMELINE_RENDER_KIND,
        "schema_version": spec.schema_version,
        "file": file_name,
        "format": spec.output.format,
        "sha256": summary["sha256"],
        "width": summary["width"],
        "height": summary["height"],
        "fps": spec.output.fps,
        "seed": spec.seed,
        "duration_ms": summary["duration_ms"],
        "quota_duration_ms": reservation_ms,
        "size_bytes": summary["size_bytes"],
        "charged": charges,
    }

    timeline_src = work / "timeline.json"
    try:
        with session_scope() as db:
            job = db.scalar(
                select(Job).where(Job.id == ctx.job.id, Job.tenant_id == ctx.job.tenant_id).with_for_update()
            )
            if (
                job is None
                or job.status != JobStatus.RUNNING
                or job.attempts != ctx.job.attempts
                or job.cancel_requested
            ):
                raise Cancelled("publish")
            dest_dir = job_dir(ctx.settings.data_dir, job.tenant_id, job.id)
            dest_dir.mkdir(parents=True, exist_ok=True)
            destination = dest_dir / file_name
            if ctx.settings.storage_backend == "s3":
                try:
                    s3 = from_settings(ctx.settings)
                    s3.put_file(object_key(job.tenant_id, job.id, file_name), output, DOWNLOADABLE[file_name])
                    if timeline_src.is_file():
                        s3.put_file(
                            object_key(job.tenant_id, job.id, "timeline.json"),
                            timeline_src,
                            DOWNLOADABLE["timeline.json"],
                        )
                except Exception as exc:
                    raise OSError("timeline render storage is unavailable") from exc
            output.replace(destination)
            if timeline_src.is_file():
                timeline_src.replace(dest_dir / "timeline.json")
            serve_asset_id: uuid.UUID | None = None
            try:
                from video_studio.serve_api import register_serve_asset

                serve_row = register_serve_asset(
                    db,
                    ctx.settings,
                    tenant_id=job.tenant_id,
                    source_path=destination,
                    filename=file_name,
                    kind="render",
                    job_id=job.id,
                )
                serve_asset_id = serve_row.id
                result["serve_asset_id"] = str(serve_row.id)
            except Exception:
                log.warning("render %s: failed to register durable serve asset", job.id, exc_info=True)

            if spec.output.destinations:
                from video_studio.db import DestinationDelivery
                from video_studio.destinations import execute_delivery

                delivery_summaries: list[dict[str, Any]] = []
                for ref in spec.output.destinations:
                    d_row = DestinationDelivery(
                        tenant_id=job.tenant_id,
                        destination_id=ref.destination_id,
                        job_id=job.id,
                        serve_asset_id=serve_asset_id,
                        source_file=file_name,
                        remote_key=ref.path,
                        status="pending",
                    )
                    db.add(d_row)
                    db.flush()
                    execute_delivery(db, ctx.settings, d_row, destination, explicit_path=ref.path)
                    delivery_summaries.append(
                        {
                            "delivery_id": str(d_row.id),
                            "destination_id": str(d_row.destination_id),
                            "status": d_row.status,
                            "attempts": d_row.attempts,
                            "remote_key": d_row.remote_key,
                            "remote_url": d_row.remote_url,
                            "last_error": d_row.last_error,
                        }
                    )
                result["destinations"] = delivery_summaries

            meter.record(db, job.tenant_id, charges, job.id, None)
            job.status, job.result, job.finished_at = JobStatus.SUCCEEDED, result, utcnow()
            job.progress, job.stage, job.detail, job.error = 1.0, None, "done", None
    except SQLAlchemyError as exc:
        raise OSError("timeline render could not be committed") from exc
    return result
