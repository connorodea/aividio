"""Cohort narration norms and age-matched channel benchmarks.

Ports both ``cohort_spec`` (narration parameter distributions across a niche's videos)
and ``benchmarks`` (age-matched views-per-day comparisons against a competitor cohort)
into a single pure, typed, tenant-isolated module. Every file read or write is scoped
under ``<data_dir>/tenants/<tenant_id>/intel/``, and external fetches sit behind
:class:`CohortProvider`.
"""

import json
import re
import statistics
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_studio.intel.providers import (
    CohortProvider,
    OfflineIntelProvider,
    safe_slug,
    tenant_intel_dir,
)
from video_studio.providers.base import ProviderError

DEFAULT_SEPARATORS: tuple[str, ...] = ("—", "–", "|", ":", "-")

DEFAULT_AGE_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("0-3d", 0.0, 3.0),
    ("3-7d", 3.0, 7.0),
    ("7-30d", 7.0, 30.0),
    ("30-90d", 30.0, 90.0),
    ("90d+", 90.0, float("inf")),
)

DEFAULT_CHANNEL_SCALE_BANDS: tuple[tuple[str, float, float], ...] = (
    ("nano", 0.0, 10_000.0),
    ("micro", 10_000.0, 100_000.0),
    ("mid", 100_000.0, 1_000_000.0),
    ("large", 1_000_000.0, float("inf")),
)

_AGE_UNITS_DAYS: dict[str, float] = {
    "second": 1.0 / 86400.0,
    "minute": 1.0 / 1440.0,
    "hour": 1.0 / 24.0,
    "day": 1.0,
    "week": 7.0,
    "month": 30.44,
    "year": 365.25,
}

_REL_AGE_RE = re.compile(r"(?:^|\s)(\d+|a|an)\s+(second|minute|hour|day|week|month|year)s?\s+ago")


@dataclass(frozen=True)
class CohortOptions:
    """Parameters controlling cohort narration-spec construction."""

    top_n: int = 20
    min_duration_s: float = 300.0
    language: str = "en"
    hook_window_s: float = 30.0
    strictness_iqr_ratio: float = 0.25
    min_convention_share: float = 0.5
    separators: tuple[str, ...] = DEFAULT_SEPARATORS


@dataclass(frozen=True)
class BenchmarkOptions:
    """Parameters controlling age-matched cohort benchmark runs."""

    age_buckets: tuple[tuple[str, float, float], ...] = DEFAULT_AGE_BUCKETS
    min_bucket_n: int = 3
    min_duration_s: int = 120
    max_age_days: float = 180.0
    min_age_floor_days: float = 0.1


DEFAULT_COHORT_OPTIONS = CohortOptions()
DEFAULT_BENCHMARK_OPTIONS = BenchmarkOptions()


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


# ---------------------------------------------------------------------------
# Cohort narration specification (pure)
# ---------------------------------------------------------------------------


def transcript_segments(record: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Extract timestamped transcript segment dicts, parsing JSON strings when needed."""
    if not isinstance(record, Mapping):
        return []
    raw = record.get("transcript")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [dict(seg) for seg in raw if isinstance(seg, Mapping) and "text" in seg]


def word_count(segments: Sequence[Mapping[str, Any]]) -> int:
    """Total space-delimited words across ``segments``."""
    return sum(len(str(seg.get("text", "")).split()) for seg in segments)


def window_text(segments: Sequence[Mapping[str, Any]], start: float, end: float) -> str:
    """Joined text of segments starting within ``[start, end]`` seconds."""
    out: list[str] = []
    for seg in segments:
        try:
            at = float(seg["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= at <= end:
            text = str(seg.get("text", "")).replace("\n", " ").strip()
            if text:
                out.append(text)
    return " ".join(out)


def title_separator(
    title: str,
    *,
    separators: Sequence[str] = DEFAULT_SEPARATORS,
) -> str | None:
    """Detect space-flanked title separator convention (e.g. ``' — '`` or ``' | '``)."""
    for sep in separators:
        if f" {sep} " in title:
            return sep
    return None


def video_metrics(
    record: Mapping[str, Any] | None,
    *,
    hook_window_s: float = 30.0,
    separators: Sequence[str] = DEFAULT_SEPARATORS,
) -> dict[str, Any] | None:
    """Compute per-video narration metrics from one transcript record, or ``None`` if unusable."""
    if not isinstance(record, Mapping):
        return None
    if record.get("status") not in (None, "success"):
        return None
    try:
        duration = float(record.get("duration_seconds") or 0.0)
    except (TypeError, ValueError):
        return None
    segments = transcript_segments(record)
    words = word_count(segments)
    if duration <= 0.0 or words == 0:
        return None
    title = str(record.get("title") or "").strip()
    return {
        "video_id": record.get("video_id"),
        "title": title,
        "duration_s": round(duration, 1),
        "words": words,
        "wpm": round(words / (duration / 60.0), 1),
        "segments": len(segments),
        "hook_words": len(window_text(segments, 0.0, hook_window_s).split()),
        "title_chars": len(title),
        "title_separator": title_separator(title, separators=separators),
        "views": record.get("view_count"),
        "published_at": record.get("published_at"),
        "auto_captions": bool(record.get("is_auto_generated")),
    }


def _pos_quantile(sorted_vals: Sequence[float], q: float) -> float:
    idx = min(max(0, int(q * len(sorted_vals))), len(sorted_vals) - 1)
    return sorted_vals[idx]


def distribution(
    values: Sequence[float | int | Any],
    *,
    strictness_iqr_ratio: float = 0.25,
) -> dict[str, Any]:
    """Median, quartiles, count, and strictness classification for numeric ``values``."""
    clean = sorted(float(v) for v in values if isinstance(v, int | float) and not isinstance(v, bool))
    if not clean:
        return {"median": None, "p25": None, "p75": None, "n": 0, "strictness": None}
    median = statistics.median(clean)
    p25 = _pos_quantile(clean, 0.25)
    p75 = _pos_quantile(clean, 0.75)
    iqr_ratio = (p75 - p25) / median if median else 0.0
    return {
        "median": round(median, 1),
        "p25": round(p25, 1),
        "p75": round(p75, 1),
        "n": len(clean),
        "strictness": "strict" if iqr_ratio <= strictness_iqr_ratio else "loose",
    }


def dominant_separator(metrics: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Most frequent title separator across ``metrics`` and its cohort share."""
    if not metrics:
        return {"separator": None, "share": 0.0}
    seps = [str(m["title_separator"]) for m in metrics if m.get("title_separator")]
    if not seps:
        return {"separator": None, "share": 0.0}
    counts: dict[str, int] = {}
    for sep in seps:
        counts[sep] = counts.get(sep, 0) + 1
    top_sep, top_count = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    return {"separator": top_sep, "share": round(top_count / len(metrics), 2)}


def build_cohort(
    metrics: Sequence[Mapping[str, Any]],
    *,
    channel: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    strictness_iqr_ratio: float = 0.25,
) -> dict[str, Any]:
    """Aggregate per-video ``metrics`` into a cohort narration specification."""
    clock = _as_utc(now) if now is not None else datetime.now(UTC)
    ch = channel if isinstance(channel, Mapping) else {}
    items = [dict(m) for m in metrics]
    return {
        "built_at": clock.isoformat(timespec="seconds"),
        "channel_id": ch.get("channel_id"),
        "channel_name": ch.get("channel_name"),
        "cohort_size": len(items),
        "scope": "narration only — palette and scene rhythm require format_spec",
        "wpm": distribution([m["wpm"] for m in items], strictness_iqr_ratio=strictness_iqr_ratio),
        "duration_s": distribution([m["duration_s"] for m in items], strictness_iqr_ratio=strictness_iqr_ratio),
        "words": distribution([m["words"] for m in items], strictness_iqr_ratio=strictness_iqr_ratio),
        "hook_words": distribution([m["hook_words"] for m in items], strictness_iqr_ratio=strictness_iqr_ratio),
        "title_chars": distribution([m["title_chars"] for m in items], strictness_iqr_ratio=strictness_iqr_ratio),
        "title_convention": dominant_separator(items),
        "auto_caption_share": (
            round(sum(1 for m in items if m.get("auto_captions")) / len(items), 2) if items else 0.0
        ),
        "videos": sorted(items, key=lambda m: -(int(m.get("views") or 0))),
    }


def prompt_block(
    cohort: Mapping[str, Any] | None,
    *,
    min_convention_share: float = 0.5,
) -> str:
    """Render ``cohort`` into plain-text script guidance, setting targets only on strict norms."""
    if not isinstance(cohort, Mapping) or not cohort.get("cohort_size"):
        return ""
    lines = [
        f"# Niche norms measured across {cohort['cohort_size']} videos in this category",
        "",
    ]
    labels = (
        ("wpm", "narration pace (words per minute)"),
        ("duration_s", "video length (seconds)"),
        ("words", "total narration words"),
        ("hook_words", "words in the opening hook window"),
        ("title_chars", "title length (characters)"),
    )
    for key, label in labels:
        dist = cohort.get(key)
        if not isinstance(dist, Mapping) or dist.get("median") is None:
            continue
        if dist.get("strictness") == "strict":
            lines.append(
                f"- {label}: aim for {dist['median']:g} (the niche holds this tightly: {dist['p25']:g}-{dist['p75']:g})"
            )
        else:
            lines.append(
                f"- {label}: anywhere in {dist['p25']:g}-{dist['p75']:g} is normal here; this is not a tight constraint"
            )
    convention = cohort.get("title_convention")
    if (
        isinstance(convention, Mapping)
        and convention.get("separator")
        and float(convention.get("share") or 0.0) >= min_convention_share
    ):
        lines.append(
            f'- titles in this niche usually read "<hook> {convention["separator"]} <subject>" '
            f"({float(convention['share']):.0%} of the cohort)"
        )
    return "\n".join(lines) + "\n"


def channel_slug_from_url(url: str) -> str:
    """Extract a filesystem-safe slug from a channel URL or identifier."""
    tail = re.sub(r"[?#].*$", "", (url or "").rstrip("/")).rsplit("/", 1)[-1]
    return safe_slug(tail, fallback="channel")


def fetch_and_build_cohort(
    channel_url: str,
    *,
    provider: CohortProvider | None = None,
    options: CohortOptions = DEFAULT_COHORT_OPTIONS,
    now: datetime | None = None,
    degrade_on_error: bool = False,
) -> dict[str, Any]:
    """Fetch channel transcripts via ``provider``, filter short clips, and build a cohort spec."""
    active_provider = provider if provider is not None else OfflineIntelProvider()
    error: str | None = None
    try:
        records = active_provider.fetch_channel_transcripts(
            channel_url,
            top_n=options.top_n,
            language=options.language,
        )
    except ProviderError as exc:
        if not degrade_on_error:
            raise
        records = []
        error = str(exc)

    parsed = [
        m
        for m in (video_metrics(r, hook_window_s=options.hook_window_s, separators=options.separators) for r in records)
        if m is not None
    ]
    kept = [m for m in parsed if m["duration_s"] >= options.min_duration_s]
    channel_meta = next((r for r in records if isinstance(r, Mapping) and r.get("channel_id")), {})
    cohort = build_cohort(
        kept,
        channel=channel_meta,
        now=now,
        strictness_iqr_ratio=options.strictness_iqr_ratio,
    )
    cohort["source_url"] = channel_url
    cohort["fetched"] = len(records)
    cohort["dropped_short"] = len(parsed) - len(kept)
    cohort["errors"] = [error] if error else []
    return cohort


def cohort_spec_path(data_dir: Path, tenant_id: uuid.UUID, channel_url_or_slug: str) -> Path:
    """Tenant-scoped path for a persisted cohort spec JSON file."""
    slug = channel_slug_from_url(channel_url_or_slug)
    return tenant_intel_dir(data_dir, tenant_id, "cohorts") / f"cohort_{slug}.json"


def save_cohort_spec(
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_url_or_slug: str,
    cohort: Mapping[str, Any],
) -> Path:
    """Write ``cohort`` to the tenant's ``intel/cohorts/`` directory."""
    path = cohort_spec_path(data_dir, tenant_id, channel_url_or_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(cohort), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_cohort_spec(data_dir: Path, tenant_id: uuid.UUID, channel_url_or_slug: str) -> dict[str, Any]:
    """Load a persisted cohort spec for ``tenant_id``; returns ``{}`` when absent or corrupt."""
    path = cohort_spec_path(data_dir, tenant_id, channel_url_or_slug)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


# ---------------------------------------------------------------------------
# Age-matched cohort benchmarks (ported from benchmarks.py + competitor_mine helpers)
# ---------------------------------------------------------------------------


def parse_relative_age(text: str) -> float | None:
    """Parse relative prose timestamps like ``'12 days ago'`` or ``'Streamed a day ago'`` into days."""
    if not isinstance(text, str):
        return None
    match = _REL_AGE_RE.search(text.strip().lower())
    if not match:
        return None
    count = 1.0 if match.group(1) in ("a", "an") else float(match.group(1))
    return count * _AGE_UNITS_DAYS[match.group(2)]


def parse_duration(text: str) -> int | None:
    """Parse ``MM:SS`` or ``HH:MM:SS`` into seconds, or ``None`` if unreadable."""
    if not isinstance(text, str):
        return None
    parts = text.strip().split(":")
    if not (2 <= len(parts) <= 3) or not all(p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def parse_views(value: Any) -> int | None:
    """Parse view counts from integers, floats, or formatted strings like ``'12,345 views'``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        return int(digits) if digits else None
    return None


def _first_present(raw: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return None


def normalize_video(
    raw: Mapping[str, Any] | None,
    *,
    min_age_floor_days: float = 0.1,
) -> dict[str, Any] | None:
    """Normalize an upstream channel/search video record, returning ``None`` if unusable."""
    if not isinstance(raw, Mapping):
        return None
    video_id = _first_present(raw, ("video_id", "videoId"))
    views = parse_views(_first_present(raw, ("number_of_views", "view_count", "views")))
    raw_age = _first_present(raw, ("age_days",))
    if isinstance(raw_age, int | float) and not isinstance(raw_age, bool):
        age_days: float | None = float(raw_age)
    else:
        age_days = parse_relative_age(str(_first_present(raw, ("published_time", "published")) or ""))
    if not video_id or views is None or age_days is None:
        return None
    dur_val = raw.get("duration_s")
    if isinstance(dur_val, int | float) and not isinstance(dur_val, bool):
        duration_s: int | None = int(dur_val)
    else:
        duration_s = parse_duration(str(_first_present(raw, ("video_length", "duration")) or ""))
    floor = max(0.001, min_age_floor_days)
    return {
        "video_id": str(video_id),
        "title": str(raw.get("title") or "").strip(),
        "author": str(raw.get("author") or raw.get("channel_name") or "").strip(),
        "channel_id": raw.get("channel_id"),
        "views": views,
        "age_days": round(age_days, 2),
        "duration_s": duration_s,
        "views_per_day": round(views / max(age_days, floor), 1),
    }


def keep_video(
    video: Mapping[str, Any],
    *,
    min_duration_s: int = 120,
    max_age_days: float = 180.0,
) -> bool:
    """Return ``True`` when ``video`` falls within ``max_age_days`` and meets ``min_duration_s``."""
    if float(video["age_days"]) > max_age_days:
        return False
    duration = video.get("duration_s")
    return duration is None or int(duration) >= min_duration_s


def dedupe_videos(videos: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first occurrence of each ``video_id``."""
    seen: dict[str, dict[str, Any]] = {}
    for video in videos:
        vid = str(video["video_id"])
        if vid not in seen:
            seen[vid] = dict(video)
    return list(seen.values())


def age_bucket(
    age_days: float,
    *,
    age_buckets: Sequence[tuple[str, float, float]] = DEFAULT_AGE_BUCKETS,
) -> str:
    """Return the label of the half-open ``[low, high)`` age band containing ``age_days``."""
    if not age_buckets:
        raise ValueError("age_buckets must not be empty")
    for label, low, high in age_buckets:
        if low <= age_days < high:
            return label
    return age_buckets[-1][0]


def channel_scale_bucket(
    subscribers: int | float,
    *,
    scale_bands: Sequence[tuple[str, float, float]] = DEFAULT_CHANNEL_SCALE_BANDS,
) -> str:
    """Return the label of the half-open ``[low, high)`` subscriber scale band containing ``subscribers``."""
    if not scale_bands:
        raise ValueError("scale_bands must not be empty")
    count = float(subscribers)
    if count < 0.0:
        raise ValueError("subscribers must be non-negative")
    for label, low, high in scale_bands:
        if low <= count < high:
            return label
    return scale_bands[-1][0]


def _resolve_comparable_dims(
    record: Mapping[str, Any],
    *,
    age_buckets: Sequence[tuple[str, float, float]],
    scale_bands: Sequence[tuple[str, float, float]],
) -> tuple[str, str, str] | None:
    raw_fmt = record.get("format")
    if not isinstance(raw_fmt, str) or not raw_fmt.strip():
        return None
    norm_fmt = raw_fmt.strip().lower()

    raw_age_bucket = record.get("age_bucket")
    if isinstance(raw_age_bucket, str) and raw_age_bucket.strip():
        resolved_age = raw_age_bucket.strip()
    else:
        raw_age_days = record.get("age_days")
        if isinstance(raw_age_days, bool) or not isinstance(raw_age_days, int | float) or raw_age_days < 0:
            return None
        resolved_age = age_bucket(float(raw_age_days), age_buckets=age_buckets)

    raw_scale = record.get("channel_scale")
    if isinstance(raw_scale, str) and raw_scale.strip():
        resolved_scale = raw_scale.strip().lower()
    else:
        raw_subs = record.get("channel_subscribers")
        if isinstance(raw_subs, bool) or not isinstance(raw_subs, int | float) or raw_subs < 0:
            return None
        resolved_scale = channel_scale_bucket(float(raw_subs), scale_bands=scale_bands)

    return norm_fmt, resolved_age, resolved_scale


def comparable_outlier_stats(
    views: int | float,
    *,
    format_name: str,
    comparable_videos: Sequence[Mapping[str, Any]],
    age_days: float | None = None,
    age_bucket_label: str | None = None,
    channel_subscribers: int | float | None = None,
    channel_scale_label: str | None = None,
    exclude_video_id: str | None = None,
    age_buckets: Sequence[tuple[str, float, float]] = DEFAULT_AGE_BUCKETS,
    scale_bands: Sequence[tuple[str, float, float]] = DEFAULT_CHANNEL_SCALE_BANDS,
) -> dict[str, Any]:
    """Compute outlier score = views / median(comparable views) for same format, age bucket and channel scale.

    Reuses ``age_bucket`` and ``percentile_rank`` and returns ``outlier_score``,
    ``comparable_median_views``, ``comparable_count`` (``n``), and matching ``comparable_video_ids``.
    """
    if isinstance(views, bool) or float(views) < 0:
        raise ValueError("views must be non-negative")
    dims = _resolve_comparable_dims(
        {
            "format": format_name,
            "age_days": age_days,
            "age_bucket": age_bucket_label,
            "channel_subscribers": channel_subscribers,
            "channel_scale": channel_scale_label,
        },
        age_buckets=age_buckets,
        scale_bands=scale_bands,
    )
    if dims is None:
        raise ValueError(
            "candidate must provide format, age_days or age_bucket, and channel_subscribers or channel_scale"
        )
    target_fmt, target_age, target_scale = dims

    seen_ids: set[str] = set()
    matching_views: list[float] = []
    matching_ids: list[str] = []
    for raw in comparable_videos:
        if not isinstance(raw, Mapping):
            continue
        vid = raw.get("video_id")
        if not isinstance(vid, str) or not vid.strip():
            continue
        vid_clean = vid.strip()
        if exclude_video_id is not None and vid_clean == exclude_video_id:
            continue
        if vid_clean in seen_ids:
            continue
        comp_views = parse_views(raw.get("views"))
        if comp_views is None or comp_views < 0:
            continue
        comp_dims = _resolve_comparable_dims(raw, age_buckets=age_buckets, scale_bands=scale_bands)
        if comp_dims != (target_fmt, target_age, target_scale):
            continue
        seen_ids.add(vid_clean)
        matching_views.append(float(comp_views))
        matching_ids.append(vid_clean)

    count = len(matching_views)
    med = float(statistics.median(matching_views)) if matching_views else None
    score = round(float(views) / med, 4) if med is not None and med > 0.0 else None
    pct = percentile_rank(float(views), matching_views) if matching_views else None
    return {
        "format": format_name.strip(),
        "age_bucket": target_age,
        "channel_scale": target_scale,
        "comparable_count": count,
        "comparable_median_views": round(med, 2) if med is not None else None,
        "outlier_score": score,
        "percentile": pct,
        "comparable_video_ids": tuple(matching_ids),
    }


def cohort_baseline(
    videos: Sequence[Mapping[str, Any]],
    *,
    age_buckets: Sequence[tuple[str, float, float]] = DEFAULT_AGE_BUCKETS,
    min_bucket_n: int = 3,
) -> dict[str, dict[str, Any]]:
    """Compute per-age-bucket median and p75 ``views_per_day`` across ``videos``."""
    grouped: dict[str, list[float]] = {label: [] for label, _, _ in age_buckets}
    for video in videos:
        try:
            bucket = age_bucket(float(video["age_days"]), age_buckets=age_buckets)
            grouped.setdefault(bucket, []).append(float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue

    out: dict[str, dict[str, Any]] = {}
    for label, rates in grouped.items():
        if not rates:
            continue
        ordered = sorted(rates)
        p75 = _pos_quantile(ordered, 0.75)
        out[label] = {
            "median": round(statistics.median(ordered), 1),
            "p75": round(p75, 1),
            "n": len(ordered),
            "reliable": len(ordered) >= min_bucket_n,
        }
    return out


def percentile_rank(value: float, population: Sequence[float]) -> float:
    """Midpoint percentile rank (``0.0``..``100.0``) of ``value`` within ``population``."""
    if not population:
        return 0.0
    below = sum(1 for v in population if v < value)
    at_or_below = sum(1 for v in population if v <= value)
    return round(100.0 * (below + at_or_below) / (2 * len(population)), 1)


def compare_videos(
    ours: Sequence[Mapping[str, Any]],
    cohort: Sequence[Mapping[str, Any]],
    *,
    age_buckets: Sequence[tuple[str, float, float]] = DEFAULT_AGE_BUCKETS,
) -> list[dict[str, Any]]:
    """Compare each video in ``ours`` against the matching age bucket in ``cohort``."""
    by_bucket: dict[str, list[float]] = {}
    for video in cohort:
        try:
            b = age_bucket(float(video["age_days"]), age_buckets=age_buckets)
            by_bucket.setdefault(b, []).append(float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue

    rows: list[dict[str, Any]] = []
    for video in ours:
        age = float(video["age_days"])
        vpd = float(video["views_per_day"])
        bucket = age_bucket(age, age_buckets=age_buckets)
        population = by_bucket.get(bucket, [])
        median = statistics.median(population) if population else 0.0
        rows.append(
            {
                "video_id": video.get("video_id"),
                "title": str(video.get("title") or ""),
                "age_days": age,
                "age_bucket": bucket,
                "views_per_day": vpd,
                "cohort_median": round(median, 1),
                "vs_cohort": round(vpd / median, 2) if median > 0.0 else None,
                "percentile": percentile_rank(vpd, population),
                "cohort_n": len(population),
            }
        )
    rows.sort(key=lambda r: -r["views_per_day"])
    return rows


def summarize_benchmark(
    rows: Sequence[Mapping[str, Any]],
    baseline: Mapping[str, Any],
    *,
    slug: str,
    cohort_size: int,
    now: datetime,
    errors: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a single benchmark summary row ready for append-only ledger persistence."""
    ratios = [float(r["vs_cohort"]) for r in rows if r.get("vs_cohort") is not None]
    percentiles = [float(r["percentile"]) for r in rows if r.get("cohort_n")]
    return {
        "at": _as_utc(now).isoformat(timespec="seconds"),
        "slug": slug,
        "our_videos": len(rows),
        "cohort_size": cohort_size,
        "median_vs_cohort": round(statistics.median(ratios), 2) if ratios else None,
        "median_percentile": round(statistics.median(percentiles), 1) if percentiles else None,
        "baseline": dict(baseline),
        "videos": [dict(r) for r in rows],
        "errors": list(errors) if errors else [],
    }


def benchmark_trend(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute deltas in headline benchmark metrics between the two most recent runs."""
    usable = [r for r in rows if isinstance(r, Mapping)]
    if len(usable) < 2:
        return {}
    previous, latest = usable[-2], usable[-1]

    def _delta(key: str) -> float | None:
        a, b = previous.get(key), latest.get(key)
        a_ok = isinstance(a, int | float) and not isinstance(a, bool)
        b_ok = isinstance(b, int | float) and not isinstance(b, bool)
        if a_ok and b_ok:
            return round(float(b) - float(a), 2)
        return None

    return {
        "since": previous.get("at"),
        "median_vs_cohort_delta": _delta("median_vs_cohort"),
        "median_percentile_delta": _delta("median_percentile"),
        "cohort_size_delta": _delta("cohort_size"),
    }


def benchmark_ledger_path(data_dir: Path, tenant_id: uuid.UUID, slug: str) -> Path:
    """Tenant-scoped append-only JSONL ledger path for channel benchmarks."""
    return tenant_intel_dir(data_dir, tenant_id, "channels", slug) / "benchmarks.jsonl"


def append_benchmark_row(
    data_dir: Path,
    tenant_id: uuid.UUID,
    slug: str,
    row: Mapping[str, Any],
) -> Path:
    """Append one benchmark summary row to the tenant's channel ledger."""
    path = benchmark_ledger_path(data_dir, tenant_id, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
    return path


def load_benchmark_rows(data_dir: Path, tenant_id: uuid.UUID, slug: str) -> list[dict[str, Any]]:
    """Load recorded benchmark rows oldest-first, skipping blank or corrupt lines."""
    path = benchmark_ledger_path(data_dir, tenant_id, slug)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def _fetch_filtered_side(
    channel_id: str,
    *,
    provider: CohortProvider,
    options: BenchmarkOptions,
    degrade_on_error: bool,
) -> tuple[list[dict[str, Any]], str | None]:
    try:
        raw = provider.fetch_channel_videos(channel_id)
    except ProviderError as exc:
        if not degrade_on_error:
            raise
        return [], f"{channel_id}: {exc}"
    normalized = [
        v for v in (normalize_video(r, min_age_floor_days=options.min_age_floor_days) for r in raw) if v is not None
    ]
    kept = [
        v for v in normalized if keep_video(v, min_duration_s=options.min_duration_s, max_age_days=options.max_age_days)
    ]
    return kept, None


def run_benchmark(
    channel: Mapping[str, Any],
    *,
    provider: CohortProvider | None = None,
    options: BenchmarkOptions = DEFAULT_BENCHMARK_OPTIONS,
    now: datetime | None = None,
    degrade_on_error: bool = False,
    data_dir: Path | None = None,
    tenant_id: uuid.UUID | None = None,
    record: bool = False,
) -> dict[str, Any]:
    """Fetch rival and own channel videos via ``provider``, compute age-matched benchmarks, and optionally append."""
    if record and (data_dir is None or tenant_id is None):
        raise ValueError("record=True requires both data_dir and tenant_id")

    active_provider = provider if provider is not None else OfflineIntelProvider()
    clock = _as_utc(now) if now is not None else datetime.now(UTC)

    ch_meta = channel.get("channel") if isinstance(channel.get("channel"), Mapping) else {}
    comp_meta = channel.get("competitors") if isinstance(channel.get("competitors"), Mapping) else {}

    slug = str(ch_meta.get("slug") or "default").strip() or "default"
    own_id = str(ch_meta.get("youtube_channel_id") or "").strip()
    rival_ids = [
        str(cid).strip() for cid in (comp_meta.get("channel_ids") or []) if isinstance(cid, str) and str(cid).strip()
    ]

    min_dur = int(comp_meta.get("min_duration_s", options.min_duration_s))
    max_age = float(comp_meta.get("max_age_days", options.max_age_days))
    eff_options = BenchmarkOptions(
        age_buckets=options.age_buckets,
        min_bucket_n=options.min_bucket_n,
        min_duration_s=min_dur,
        max_age_days=max_age,
        min_age_floor_days=options.min_age_floor_days,
    )

    errors: list[str] = []
    cohort_videos: list[dict[str, Any]] = []
    for cid in rival_ids:
        vids, err = _fetch_filtered_side(
            cid,
            provider=active_provider,
            options=eff_options,
            degrade_on_error=degrade_on_error,
        )
        cohort_videos.extend(vids)
        if err:
            errors.append(err)
    cohort_videos = dedupe_videos(cohort_videos)

    ours: list[dict[str, Any]] = []
    if own_id:
        # Own-channel fetch failures degrade when degrade_on_error=True; cohort baseline is still preserved.
        ours, err = _fetch_filtered_side(
            own_id,
            provider=active_provider,
            options=eff_options,
            degrade_on_error=degrade_on_error,
        )
        if err:
            errors.append(err)
    else:
        errors.append("channel.youtube_channel_id is not set — cohort baseline only")

    comparison = compare_videos(ours, cohort_videos, age_buckets=eff_options.age_buckets)
    baseline = cohort_baseline(
        cohort_videos,
        age_buckets=eff_options.age_buckets,
        min_bucket_n=eff_options.min_bucket_n,
    )
    summary = summarize_benchmark(
        comparison,
        baseline,
        slug=slug,
        cohort_size=len(cohort_videos),
        now=clock,
        errors=errors,
    )
    if record and data_dir is not None and tenant_id is not None:
        append_benchmark_row(data_dir, tenant_id, slug, summary)
    return summary
