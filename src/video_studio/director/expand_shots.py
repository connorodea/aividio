"""Per-section extra-shot expansion pass for normalized stock clips and animated stills (G131).

Reuses Studio's `MediaProvider` protocol, `render_filters` grading presets, and bounded FFmpeg
execution (`run_bounded`) with zero hardcoded machine paths, API keys, or fixed topics.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from video_studio.path_guard import PathGuardError, require_regular_file
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import MediaProvider, ProviderError
from video_studio.render import _ffmpeg
from video_studio.render_filters import ClipFilterSpec, build_single_filter_expr
from video_studio.timeline import Provenance

log = logging.getLogger(__name__)

DEFAULT_MAX_FILE_BYTES = 30 * 1024 * 1024
MOTION_PRESETS = frozenset({"zoom_in", "zoom_out", "pan_left", "pan_right"})
LOOK_PRESET_FILTERS: dict[str, tuple[ClipFilterSpec, ...]] = {
    "cinematic": (
        ClipFilterSpec(name="contrast", value=1.12, brightness=0.02, saturation=1.15),
        ClipFilterSpec(name="vignette", strength=0.45),
    ),
    "dramatic": (
        ClipFilterSpec(name="contrast", value=1.22, brightness=-0.03, saturation=1.08),
        ClipFilterSpec(name="vignette", strength=0.6),
    ),
    "noir": (
        ClipFilterSpec(name="grayscale", strength=1.0),
        ClipFilterSpec(name="vignette", strength=0.6),
    ),
    "warm": (
        ClipFilterSpec(name="sepia", strength=0.3),
        ClipFilterSpec(name="contrast", value=1.08, saturation=1.12),
    ),
}


@dataclass(frozen=True)
class SectionExpansionSpec:
    """Parameters describing extra stock clips and generated animated stills for one section."""

    section_index: int
    topic: str
    stock_queries: tuple[str, ...] = ()
    image_prompts: tuple[str, ...] = ()
    target_stock_clips: int = 5
    target_generated_stills: int = 2
    max_clip_duration_s: float = 20.0
    still_duration_s: float = 6.0
    canvas: tuple[int, int] = (1920, 1080)
    fps: int = 30
    motion: str = "zoom_in"
    look: str = "natural"
    grade_filter: str | None = None
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES


@dataclass(frozen=True)
class ExpandedShot:
    path: Path
    section_index: int
    shot_index: int
    source_kind: str  # "stock_video" | "animated_still"
    query: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "section_index": self.section_index,
            "shot_index": self.shot_index,
            "source_kind": self.source_kind,
            "query": self.query,
            "provenance": self.provenance.model_dump(mode="json"),
        }


@dataclass(frozen=True)
class SectionExpansionResult:
    section_index: int
    topic: str
    stock_clips: tuple[ExpandedShot, ...]
    animated_still_clips: tuple[ExpandedShot, ...]
    skipped_errors: tuple[str, ...] = field(default_factory=tuple)

    @property
    def all_clips(self) -> tuple[ExpandedShot, ...]:
        return (*self.stock_clips, *self.animated_still_clips)

    def to_dict(self) -> dict[str, Any]:
        return {
            "section_index": self.section_index,
            "topic": self.topic,
            "stock_count": len(self.stock_clips),
            "animated_still_count": len(self.animated_still_clips),
            "total_count": len(self.all_clips),
            "clips": [c.to_dict() for c in self.all_clips],
            "skipped_errors": list(self.skipped_errors),
        }


def _resolve_grade_filter(look: str, explicit_filter: str | None) -> str | None:
    if explicit_filter and explicit_filter.strip():
        return explicit_filter.strip()
    if not look or look == "natural":
        return None
    specs = LOOK_PRESET_FILTERS.get(look.strip().lower())
    if specs is not None:
        return ",".join(build_single_filter_expr(s) for s in specs)
    try:
        return build_single_filter_expr(ClipFilterSpec(name=look.strip().lower()))  # type: ignore[arg-type]
    except ValueError:
        return None


def _run_ffmpeg(args: list[str], *, timeout_s: int = 120) -> None:
    cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-protocol_whitelist", "file", *args]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RuntimeError(f"ffmpeg failed: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip()[-300:]
        raise RuntimeError(f"ffmpeg exited {proc.returncode}: {tail}")


def normalize_and_grade_clip(
    input_path: Path,
    output_path: Path,
    *,
    canvas: tuple[int, int] = (1920, 1080),
    fps: int = 30,
    max_duration_s: float = 20.0,
    grade_filter: str | None = None,
) -> Path:
    """Normalize a stock video clip to `canvas @ fps` (audio stripped, capped) and apply optional grading."""
    w, h = canvas
    filters = [
        f"scale={w}:{h}:force_original_aspect_ratio=decrease",
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
        "setsar=1",
        f"fps={fps}",
    ]
    if grade_filter:
        filters.append(grade_filter)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-i",
            str(input_path),
            "-vf",
            ",".join(filters),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-t",
            f"{max(0.5, float(max_duration_s)):.3f}",
            str(output_path),
        ]
    )
    return output_path


def animate_still_ken_burns(
    image_path: Path,
    output_path: Path,
    *,
    duration_s: float = 6.0,
    canvas: tuple[int, int] = (1920, 1080),
    fps: int = 30,
    motion: str = "zoom_in",
    grade_filter: str | None = None,
) -> Path:
    """Convert a still image into a normalized, graded Ken Burns motion MP4 clip."""
    w, h = canvas
    total_frames = max(1, int(round(max(0.5, duration_s) * fps)))
    up_w, up_h = w * 2, h * 2
    tail = f":d={total_frames}:s={w}x{h}:fps={fps}"
    if motion == "zoom_out":
        zp = f"zoompan=z='max(1.0,1.15-0.15*on/{total_frames})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'{tail}"
    elif motion == "pan_left":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{total_frames})':y='ih/2-(ih/zoom/2)'{tail}"
    elif motion == "pan_right":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(on/{total_frames})':y='ih/2-(ih/zoom/2)'{tail}"
    else:
        zp = f"zoompan=z='min(zoom+0.0015,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'{tail}"

    filters = [
        f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase",
        f"crop={up_w}:{up_h}",
        zp,
        "setsar=1",
    ]
    if grade_filter:
        filters.append(grade_filter)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-loop",
            "1",
            "-i",
            str(image_path),
            "-vf",
            ",".join(filters),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-t",
            f"{max(0.5, float(duration_s)):.3f}",
            "-an",
            str(output_path),
        ]
    )
    return output_path


def expand_section_shots(
    spec: SectionExpansionSpec,
    work_dir: Path,
    *,
    stock_provider: MediaProvider | None = None,
    image_provider: MediaProvider | None = None,
) -> SectionExpansionResult:
    """Run an extra-shot expansion pass for one section, producing normalized graded clips."""
    out_dir = Path(work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    w, h = spec.canvas
    grade = _resolve_grade_filter(spec.look, spec.grade_filter)

    stock_clips: list[ExpandedShot] = []
    still_clips: list[ExpandedShot] = []
    errors: list[str] = []
    seen_paths: set[str] = set()
    shot_idx = 0

    with tempfile.TemporaryDirectory(prefix=f"vs-expand-s{spec.section_index}-") as scratch:
        scratch_dir = Path(scratch)

        # 1. Extra stock clips.
        if stock_provider is not None and spec.stock_queries and spec.target_stock_clips > 0:
            raw_dir = scratch_dir / "stock"
            query_count = len(spec.stock_queries)
            attempt = 0
            max_attempts = max(spec.target_stock_clips * 2, query_count)
            while len(stock_clips) < spec.target_stock_clips and attempt < max_attempts:
                query = spec.stock_queries[attempt % query_count]
                fetch_idx = attempt // query_count
                attempt += 1
                try:
                    media = stock_provider.fetch(query, fetch_idx, raw_dir, w, h)
                except (ProviderError, RuntimeError, OSError) as exc:
                    errors.append(f"stock fetch failed for {query!r}: {exc}")
                    continue
                try:
                    checked_media = require_regular_file(
                        media.path,
                        allowed_root=scratch_dir,
                        max_bytes=spec.max_file_bytes,
                        label="stock clip",
                    )
                except PathGuardError as exc:
                    errors.append(f"stock clip rejected for {query!r}: {exc}")
                    continue
                if str(checked_media) in seen_paths:
                    continue
                seen_paths.add(str(checked_media))

                final_path = out_dir / f"extra_{spec.section_index}_{shot_idx}.mp4"
                try:
                    if media.kind == "image":
                        animate_still_ken_burns(
                            checked_media,
                            final_path,
                            duration_s=spec.still_duration_s,
                            canvas=spec.canvas,
                            fps=spec.fps,
                            motion=spec.motion,
                            grade_filter=grade,
                        )
                    else:
                        normalize_and_grade_clip(
                            checked_media,
                            final_path,
                            canvas=spec.canvas,
                            fps=spec.fps,
                            max_duration_s=spec.max_clip_duration_s,
                            grade_filter=grade,
                        )
                except RuntimeError as exc:
                    errors.append(f"normalize/grade failed for {media.path.name}: {exc}")
                    continue

                stock_clips.append(
                    ExpandedShot(
                        path=final_path,
                        section_index=spec.section_index,
                        shot_index=shot_idx,
                        source_kind="stock_video" if media.kind != "image" else "animated_still",
                        query=query,
                        provenance=media.provenance,
                    )
                )
                shot_idx += 1

        # 2. Generated stills animated with Ken Burns motion + grading.
        if image_provider is not None and spec.image_prompts and spec.target_generated_stills > 0:
            img_dir = scratch_dir / "stills"
            for idx, prompt in enumerate(spec.image_prompts[: spec.target_generated_stills]):
                try:
                    media = image_provider.fetch(prompt, idx, img_dir, w, h)
                except (ProviderError, RuntimeError, OSError) as exc:
                    errors.append(f"image generation failed for prompt {idx}: {exc}")
                    continue
                try:
                    checked_still = require_regular_file(
                        media.path,
                        allowed_root=scratch_dir,
                        max_bytes=spec.max_file_bytes,
                        label="generated still",
                    )
                except PathGuardError as exc:
                    errors.append(f"generated still rejected for prompt {idx}: {exc}")
                    continue
                final_path = out_dir / f"extra_{spec.section_index}_{shot_idx}.mp4"
                try:
                    animate_still_ken_burns(
                        checked_still,
                        final_path,
                        duration_s=spec.still_duration_s,
                        canvas=spec.canvas,
                        fps=spec.fps,
                        motion=spec.motion,
                        grade_filter=grade,
                    )
                except RuntimeError as exc:
                    errors.append(f"ken burns animation failed for prompt {idx}: {exc}")
                    continue
                still_clips.append(
                    ExpandedShot(
                        path=final_path,
                        section_index=spec.section_index,
                        shot_index=shot_idx,
                        source_kind="animated_still",
                        query=prompt,
                        provenance=media.provenance,
                    )
                )
                shot_idx += 1

    return SectionExpansionResult(
        section_index=spec.section_index,
        topic=spec.topic,
        stock_clips=tuple(stock_clips),
        animated_still_clips=tuple(still_clips),
        skipped_errors=tuple(errors),
    )


def expand_sections(
    specs: Sequence[SectionExpansionSpec],
    work_dir: Path,
    *,
    stock_provider: MediaProvider | None = None,
    image_provider: MediaProvider | None = None,
) -> list[SectionExpansionResult]:
    """Run the extra-shot expansion pass for every section in `specs`."""
    return [
        expand_section_shots(
            spec,
            work_dir,
            stock_provider=stock_provider,
            image_provider=image_provider,
        )
        for spec in specs
    ]
