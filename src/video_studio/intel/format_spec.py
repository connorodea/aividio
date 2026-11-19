"""Extract a reusable format specification (channel style profile) from a reference video.

All analysis functions are pure and typed: they operate over :class:`ReferenceVideo` data,
transcript segments, scene-cut timestamps, and local frame images. Thresholds and window
lengths are either derived from the input data (or an optional cohort baseline) or passed
in explicitly via :class:`StyleThresholds` / :class:`FormatSpecOptions`.
"""

import itertools
import json
import re
import shutil
import statistics
import tempfile
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from video_studio.intel.providers import (
    OfflineIntelProvider,
    ReferenceVideo,
    ReferenceVideoProvider,
    safe_slug,
    tenant_intel_dir,
)

_YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})")
_BARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


@dataclass(frozen=True)
class StyleThresholds:
    """Caller-configurable pace and cut-length boundaries when no cohort baseline is supplied."""

    slow_wpm_max: float = 130.0
    medium_wpm_max: float = 160.0
    slow_scene_min_s: float = 20.0
    medium_scene_min_s: float = 8.0


DEFAULT_STYLE_THRESHOLDS = StyleThresholds()


@dataclass(frozen=True)
class FormatSpecOptions:
    """Parameters controlling format-spec extraction."""

    palette_colors: int = 5
    quantize_step: int = 32
    sample_frames: int = 12
    scene_threshold: float = 0.10
    hook_window_s: float | None = None
    close_window_s: float | None = None
    long_pause_s: float | None = None
    min_chapter_gap_s: float = 2.0
    cut_proximity_s: float = 3.0
    hook_fraction: float = 0.25
    close_fraction: float = 0.25
    style_thresholds: StyleThresholds = DEFAULT_STYLE_THRESHOLDS


DEFAULT_FORMAT_SPEC_OPTIONS = FormatSpecOptions()


def hhmmss(seconds: float) -> str:
    """Format non-negative seconds as ``HH:MM:SS``."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def extract_video_id(url_or_id: str) -> str:
    """Extract an 11-character video ID from a URL or bare ID, raising ``ValueError`` if invalid."""
    text = (url_or_id or "").strip()
    match = _YT_ID_RE.search(text)
    if match:
        return match.group(1)
    if _BARE_ID_RE.match(text):
        return text
    raise ValueError(f"could not parse video ID from {url_or_id!r}")


def quantize_color(rgb: tuple[int, int, int], step: int = 32) -> tuple[int, int, int]:
    """Floor each RGB channel to a multiple of ``step``."""
    if step < 1 or step > 256:
        raise ValueError("step must be between 1 and 256")
    r, g, b = rgb
    return ((r // step) * step, (g // step) * step, (b // step) * step)


def dominant_palette(
    frames: Sequence[Path],
    k: int = 5,
    *,
    step: int = 32,
    sample_size: tuple[int, int] = (64, 36),
) -> list[dict[str, Any]]:
    """Extract top ``k`` dominant quantized RGB colors across ``frames``."""
    if k <= 0:
        return []
    bucket: Counter[tuple[int, int, int]] = Counter()
    for frame_path in frames:
        try:
            with Image.open(frame_path) as im:
                rgb_im = im.convert("RGB").resize(sample_size)
                raw = rgb_im.tobytes()
                for idx in range(0, len(raw), 3):
                    px = (raw[idx], raw[idx + 1], raw[idx + 2])
                    bucket[quantize_color(px, step=step)] += 1
        except (OSError, UnidentifiedImageError, ValueError):
            continue
    total = sum(bucket.values())
    if total == 0:
        return []
    return [
        {
            "rgb": list(rgb),
            "hex": f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}",
            "share": round(count / total, 4),
        }
        for rgb, count in bucket.most_common(k)
    ]


def _quantile_at(sorted_values: Sequence[float], q: float) -> float:
    idx = min(max(0, int(q * len(sorted_values))), len(sorted_values) - 1)
    return sorted_values[idx]


def compute_cadence(
    transcript: Sequence[Mapping[str, Any]],
    *,
    long_pause_s: float | None = None,
) -> dict[str, Any]:
    """Compute pause distribution between consecutive transcript segments.

    When ``long_pause_s`` is omitted, the long-pause threshold is derived from the
    observed gap distribution (``max(p75, median * 2)`` over gaps, or ``None`` if no
    positive pauses exist) rather than a hardcoded constant.
    """
    gaps: list[float] = []
    for first, second in itertools.pairwise(transcript):
        first_end = float(first["start"]) + float(first["duration"])
        gap = max(0.0, float(second["start"]) - first_end)
        gaps.append(gap)
    if not gaps:
        return {
            "median_gap_s": 0.0,
            "p90_gap_s": 0.0,
            "p99_gap_s": 0.0,
            "long_pause_threshold_s": long_pause_s,
            "long_pauses": 0,
        }
    gaps_sorted = sorted(gaps)
    median_gap = statistics.median(gaps_sorted)
    p75_gap = _quantile_at(gaps_sorted, 0.75)
    p90_gap = _quantile_at(gaps_sorted, 0.90)
    p99_gap = _quantile_at(gaps_sorted, 0.99)

    if long_pause_s is not None:
        threshold = long_pause_s
        long_pauses = sum(1 for g in gaps if g >= threshold)
    elif max(gaps_sorted) <= 0.0:
        threshold = 0.0
        long_pauses = 0
    else:
        positive_p75 = p75_gap if p75_gap > 0.0 else max(gaps_sorted)
        threshold = max(positive_p75, median_gap * 2.0)
        long_pauses = sum(1 for g in gaps if g > 0.0 and g >= threshold)

    return {
        "median_gap_s": round(median_gap, 3),
        "p90_gap_s": round(p90_gap, 3),
        "p99_gap_s": round(p99_gap, 3),
        "long_pause_threshold_s": round(threshold, 3),
        "long_pauses": long_pauses,
    }


def detect_chapter_beats(
    transcript: Sequence[Mapping[str, Any]],
    scene_times: Sequence[float],
    *,
    min_gap: float = 2.0,
    cut_proximity_s: float = 3.0,
) -> list[dict[str, Any]]:
    """Identify chapter beats from transcript pauses >= ``min_gap`` and nearby scene cuts."""
    beats: list[dict[str, Any]] = []
    for first, second in itertools.pairwise(transcript):
        first_end = float(first["start"]) + float(first["duration"])
        gap = float(second["start"]) - first_end
        if gap >= min_gap:
            ts = float(second["start"])
            near_cut = any(abs(ts - float(cut)) < cut_proximity_s for cut in scene_times)
            beats.append(
                {
                    "timestamp": round(ts, 2),
                    "hhmmss": hhmmss(ts),
                    "gap_s": round(gap, 2),
                    "near_scene_cut": near_cut,
                }
            )
    return beats


def transcript_window(
    transcript: Sequence[Mapping[str, Any]],
    start: float,
    end: float,
) -> str:
    """Join transcript text for segments whose ``start`` falls in ``[start, end]``."""
    parts: list[str] = []
    for seg in transcript:
        seg_start = float(seg["start"])
        if start <= seg_start <= end:
            text = str(seg.get("text", "")).replace("\n", " ").strip()
            if text:
                parts.append(text)
    return " ".join(parts)


def derive_style_brief(
    duration_s: float,
    transcript: Sequence[Mapping[str, Any]],
    scene_times: Sequence[float],
    palette: Sequence[Mapping[str, Any]],
    wpm: float,
    *,
    thresholds: StyleThresholds = DEFAULT_STYLE_THRESHOLDS,
    hook_window_s: float | None = None,
    cohort: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive a structured style brief from measured metrics and optional cohort quartiles."""
    avg_scene = duration_s / max(len(scene_times), 1) if duration_s > 0 else 0.0

    cohort_wpm = (cohort or {}).get("wpm") if isinstance(cohort, Mapping) else None
    if isinstance(cohort_wpm, Mapping) and cohort_wpm.get("p25") and cohort_wpm.get("p75"):
        slow_wpm = float(cohort_wpm["p25"])
        med_wpm = float(cohort_wpm["p75"])
    else:
        slow_wpm = thresholds.slow_wpm_max
        med_wpm = thresholds.medium_wpm_max

    pace = "slow" if wpm < slow_wpm else "medium" if wpm <= med_wpm else "fast"
    if avg_scene >= thresholds.slow_scene_min_s:
        visual = "long-hold scenes"
    elif avg_scene >= thresholds.medium_scene_min_s:
        visual = "medium-cut montage"
    else:
        visual = "fast-cut montage"

    tone_hint = (
        "measured, reflective"
        if pace == "slow" and avg_scene >= thresholds.medium_scene_min_s
        else "energetic, direct"
        if pace == "fast" or avg_scene < thresholds.medium_scene_min_s
        else "conversational, steady"
    )

    eff_hook_s = hook_window_s if hook_window_s is not None else round(duration_s * 0.25, 2)
    hook_text = transcript_window(transcript, 0.0, eff_hook_s)
    hook_pattern = "question_lead" if "?" in hook_text else "statement_lead" if hook_text else "silent_open"

    return {
        "narration_pace": pace,
        "narration_wpm_target": round(wpm),
        "visual_style": visual,
        "avg_scene_length_target_s": round(avg_scene, 1),
        "tone_hint": tone_hint,
        "duration_target_s": round(duration_s),
        "hook_pattern": hook_pattern,
        "palette_hex": [str(entry["hex"]) for entry in palette if "hex" in entry],
    }


def build_format_spec(
    video: ReferenceVideo,
    *,
    options: FormatSpecOptions = DEFAULT_FORMAT_SPEC_OPTIONS,
    cohort: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a complete format-spec dictionary from a :class:`ReferenceVideo`."""
    duration_s = max(0.0, float(video.duration_s))
    palette = dominant_palette(
        video.frame_paths,
        k=options.palette_colors,
        step=options.quantize_step,
    )
    total_words = sum(len(str(seg.get("text", "")).split()) for seg in video.transcript)
    minutes = duration_s / 60.0 if duration_s > 0 else 0.0
    wpm = total_words / minutes if minutes > 0 and total_words > 0 else 0.0

    hook_end = (
        options.hook_window_s if options.hook_window_s is not None else round(duration_s * options.hook_fraction, 2)
    )
    close_span = (
        options.close_window_s if options.close_window_s is not None else round(duration_s * options.close_fraction, 2)
    )
    close_start = max(0.0, round(duration_s - close_span, 2))

    cuts = len(video.scene_times)
    avg_scene_s = round(duration_s / max(cuts, 1), 2) if duration_s > 0 else 0.0
    cuts_per_min = round(cuts / minutes, 2) if minutes > 0 else 0.0

    return {
        "video_id": video.video_id,
        "source_url": video.source_url,
        "title": video.title,
        "channel": video.channel,
        "duration_s": duration_s,
        "duration_hhmmss": hhmmss(duration_s),
        "structure": {
            "scene_cuts": cuts,
            "avg_scene_length_s": avg_scene_s,
            "cuts_per_minute": cuts_per_min,
        },
        "narration": {
            "total_words": total_words,
            "wpm": round(wpm, 1),
            "transcript_segments": len(video.transcript),
            "cadence": compute_cadence(video.transcript, long_pause_s=options.long_pause_s),
        },
        "hook": {
            "window_s": [0.0, hook_end],
            "text": transcript_window(video.transcript, 0.0, hook_end),
        },
        "cta_or_close": {
            "window_s": [close_start, duration_s],
            "text": transcript_window(video.transcript, close_start, duration_s),
        },
        "chapter_beats": detect_chapter_beats(
            video.transcript,
            video.scene_times,
            min_gap=options.min_chapter_gap_s,
            cut_proximity_s=options.cut_proximity_s,
        ),
        "visual_palette": palette,
        "metadata": {
            "tags": list(video.tags),
            "categories": list(video.categories),
            "view_count": video.view_count,
            "like_count": video.like_count,
            "upload_date": video.upload_date,
            "fps": video.fps,
        },
        "derived_style_brief": derive_style_brief(
            duration_s,
            video.transcript,
            video.scene_times,
            palette,
            wpm,
            thresholds=options.style_thresholds,
            hook_window_s=hook_end,
            cohort=cohort,
        ),
    }


def format_spec_path(data_dir: Path, tenant_id: uuid.UUID, video_id: str) -> Path:
    """Tenant-scoped path for a persisted format spec."""
    slug = safe_slug(video_id, fallback="video")
    return tenant_intel_dir(data_dir, tenant_id, "specs") / f"{slug}.json"


def save_format_spec(
    data_dir: Path,
    tenant_id: uuid.UUID,
    video_id: str,
    spec: Mapping[str, Any],
) -> Path:
    """Persist ``spec`` under the tenant's ``intel/specs/`` directory."""
    path = format_spec_path(data_dir, tenant_id, video_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(spec), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_format_spec(data_dir: Path, tenant_id: uuid.UUID, video_id: str) -> dict[str, Any]:
    """Load a persisted format spec for ``tenant_id``; returns ``{}`` if absent or invalid."""
    path = format_spec_path(data_dir, tenant_id, video_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def extract_format_spec(
    url_or_id: str,
    *,
    data_dir: Path,
    tenant_id: uuid.UUID,
    provider: ReferenceVideoProvider | None = None,
    options: FormatSpecOptions = DEFAULT_FORMAT_SPEC_OPTIONS,
    cohort: Mapping[str, Any] | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Fetch a reference video via ``provider`` in a tenant-scoped workdir and build its format spec."""
    active_provider = provider if provider is not None else OfflineIntelProvider()
    scratch_parent = tenant_intel_dir(data_dir, tenant_id, "scratch")
    scratch_parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="ref_", dir=scratch_parent))
    try:
        video = active_provider.fetch_reference_video(
            url_or_id,
            work_dir,
            sample_frames=options.sample_frames,
            scene_threshold=options.scene_threshold,
        )
        spec = build_format_spec(video, options=options, cohort=cohort)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if persist:
        save_format_spec(data_dir, tenant_id, spec["video_id"], spec)
    return spec
