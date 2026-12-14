"""Retention at timeline events: hook and opening-segment retention mapped to timeline events (VS-15-011).

Builds on VS-12-007 authorized YouTube Analytics v2 retention ingestion (`video_studio.youtube_analytics`) and
per-format specs (`video_studio.intel.format_spec` or tenant-configured `retention_format_specs`) without
hardcoding any hook-window constant.

Invariants:
1. Per-format hook window: `hook_window_s` MUST come from the resolved format spec (inline `format_spec`,
   tenant-saved `retention_format_specs` row, or tenant-scoped `intel/specs/<id>.json`), never a constant.
2. Deterministic timeline mapping: every authorized retention point is stored with its exact time (`time_ms`,
   `time_s`, `elapsed_ratio`) and deterministically mapped to the timeline event (`scene` or `shot` id) covering
   that time; points with negative time or time beyond the video duration are rejected with 422.
3. Missing retention curves are stored explicitly as `retention_status="unavailable"` with `None` ratios and
   zero stored points — never synthesized as `0.0`. Retrieval timestamp (`retrieved_at`) and canonical
   `metric_definitions` are always persisted alongside the snapshot and every stored point.
4. Strict tenant isolation: every lookup (`job_id`, `publication_id`, `youtube_analytics_record_id`,
   `snapshot_id`, `format_key`, `intel_format_spec_id`) filters by `tenant_id` and raises 404 on cross-tenant
   access.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import (
    Job,
    Publication,
    RetentionFormatSpecRow,
    RetentionTimelinePointRow,
    RetentionTimelineSnapshotRow,
    YouTubeVideoAnalytics,
    utcnow,
)
from video_studio.intel import format_spec as intel_format_spec
from video_studio.storage import job_dir
from video_studio.timeline import Timeline
from video_studio.youtube_analytics import METRIC_DEFINITIONS as YT_METRIC_DEFINITIONS
from video_studio.youtube_analytics import _extract_duration_ms

SCHEMA_VERSION: Final = "retention_timeline.v1"
FORMAT_SPEC_SCHEMA_VERSION: Final = "retention_format_spec.v1"
_FORMAT_KEY_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

EventKind = Literal["scene", "shot"]
RetentionStatus = Literal["available", "unavailable"]


class RetentionTimelineNotFoundError(LookupError):
    """Raised with strict HTTP 404 semantics for missing or cross-tenant retention timeline resources."""


class RetentionTimelineValidationError(ValueError):
    """Raised with HTTP 422 semantics when format specs, timeline events, or retention points are invalid."""


@dataclass(frozen=True, slots=True)
class RetentionMetricDefinition:
    """Canonical definition persisted with stored retention points and timeline summaries."""

    name: str
    source_metric: str
    unit: str
    aggregation: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "source_metric": self.source_metric,
            "unit": self.unit,
            "aggregation": self.aggregation,
            "description": self.description,
        }


RETENTION_METRIC_DEFINITIONS: Final[dict[str, RetentionMetricDefinition]] = {
    "audience_watch_ratio": RetentionMetricDefinition(
        name="audience_watch_ratio",
        source_metric=YT_METRIC_DEFINITIONS["audience_watch_ratio"].youtube_metric,
        unit=YT_METRIC_DEFINITIONS["audience_watch_ratio"].unit,
        aggregation=YT_METRIC_DEFINITIONS["audience_watch_ratio"].aggregation,
        description=(
            "Authorized audience watch ratio at a playback timestamp along the published video timeline "
            "(values > 1.0 can occur when viewers rewatch a segment; unavailable curves are never zero-filled)."
        ),
    ),
    "relative_retention_performance": RetentionMetricDefinition(
        name="relative_retention_performance",
        source_metric=YT_METRIC_DEFINITIONS["relative_retention_performance"].youtube_metric,
        unit=YT_METRIC_DEFINITIONS["relative_retention_performance"].unit,
        aggregation=YT_METRIC_DEFINITIONS["relative_retention_performance"].aggregation,
        description=(
            "Authorized retention performance relative to comparable-length videos (0.0-1.0) when returned "
            "by the platform; None when unavailable."
        ),
    ),
    "hook_retention": RetentionMetricDefinition(
        name="hook_retention",
        source_metric="audienceWatchRatio[0..format_spec.hook_window_s]",
        unit="ratio",
        aggregation="window_end_and_mean",
        description=(
            "Audience retention summary over the per-format hook window [0, hook_window_s] configured in "
            "the video's format spec (never a hardcoded constant). None / unavailable when curve is missing."
        ),
    ),
    "opening_segment_retention": RetentionMetricDefinition(
        name="opening_segment_retention",
        source_metric="audienceWatchRatio[0..opening_segment_window_s]",
        unit="ratio",
        aggregation="window_end_and_mean",
        description=(
            "Audience retention summary over the format spec's opening_segment_window_s, or the span of "
            "the opening timeline event(s) covering the hook window when not explicitly set. None when unavailable."
        ),
    ),
    "timeline_event_retention": RetentionMetricDefinition(
        name="timeline_event_retention",
        source_metric="audienceWatchRatio[event.start_ms..event.end_ms)",
        unit="ratio",
        aggregation="per_event_summary",
        description=(
            "Authorized retention points deterministically mapped to each timeline scene or shot interval "
            "([start_ms, end_ms), with exact-end boundary coverage on the terminal event)."
        ),
    ),
}


def metric_definitions_snapshot() -> dict[str, dict[str, str]]:
    """Return a JSON-serializable copy of canonical retention-at-timeline-event metric definitions."""
    return {key: defn.to_dict() for key, defn in RETENTION_METRIC_DEFINITIONS.items()}


def _require_finite_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RetentionTimelineValidationError(f"{field_name} must be a finite number")
    out = float(value)
    if not math.isfinite(out):
        raise RetentionTimelineValidationError(f"{field_name} must be finite")
    return out


def _require_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RetentionTimelineValidationError(f"{field_name} must be an integer")
    return int(value)


def normalize_format_key(format_key: str) -> str:
    cleaned = str(format_key or "").strip().lower()
    if not _FORMAT_KEY_RE.fullmatch(cleaned):
        raise RetentionTimelineValidationError(
            "format_key must be 1-64 lowercase ASCII letters, digits, hyphens, or underscores "
            "(starting with a letter or digit)"
        )
    return cleaned


def _require_aware_utc(ts: datetime | str | None, *, default_now: bool = False) -> datetime:
    if ts is None:
        if default_now:
            return utcnow().astimezone(UTC)
        raise RetentionTimelineValidationError("retrieved_at is required")
    if isinstance(ts, str):
        raw = ts.strip()
        if not raw:
            raise RetentionTimelineValidationError("retrieved_at must be a non-empty ISO-8601 timestamp")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise RetentionTimelineValidationError(f"invalid retrieved_at timestamp: {ts!r}") from exc
    elif isinstance(ts, datetime):
        parsed = ts
    else:
        raise RetentionTimelineValidationError("retrieved_at must be a datetime or ISO-8601 string")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RetentionTimelineValidationError("retrieved_at must be timezone-aware")
    return parsed.astimezone(UTC)


# ---------------------------------------------------------------------------
# 1. Per-Format Spec (hook_window_s is NEVER a hardcoded constant)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RetentionFormatSpec:
    """Per-format retention window configuration read from a format spec."""

    format_key: str
    hook_window_s: float
    opening_segment_window_s: float | None = None
    source: str = "format_spec"
    description: str = ""
    spec_metadata: dict[str, Any] = field(default_factory=dict)
    spec_version: str = FORMAT_SPEC_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "format_key", normalize_format_key(self.format_key))
        hook_s = _require_finite_float(self.hook_window_s, field_name="hook_window_s")
        if hook_s <= 0.0:
            raise RetentionTimelineValidationError("hook_window_s must be > 0")
        object.__setattr__(self, "hook_window_s", round(hook_s, 6))
        if self.opening_segment_window_s is not None:
            open_s = _require_finite_float(self.opening_segment_window_s, field_name="opening_segment_window_s")
            if open_s < hook_s:
                raise RetentionTimelineValidationError("opening_segment_window_s must be >= hook_window_s")
            object.__setattr__(self, "opening_segment_window_s", round(open_s, 6))

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_key": self.format_key,
            "hook_window_s": self.hook_window_s,
            "opening_segment_window_s": self.opening_segment_window_s,
            "source": self.source,
            "description": self.description,
            "spec_metadata": dict(self.spec_metadata),
            "spec_version": self.spec_version,
        }


def extract_format_spec(
    raw_spec: Mapping[str, Any],
    *,
    default_format_key: str | None = None,
    source: str = "inline_format_spec",
) -> RetentionFormatSpec:
    """Parse a per-format `RetentionFormatSpec` from either a direct spec dict or `intel.format_spec` output.

    Supports both:
    - Direct format spec: `{"format_key": "short", "hook_window_s": 3.0, "opening_segment_window_s": 10.0}`
    - `video_studio.intel.format_spec.build_format_spec()` shape:
      `{"video_id": "...", "hook": {"window_s": [0.0, 5.0]}, ...}`

    Never substitutes a hardcoded constant when `hook_window_s` is absent.
    """
    if not isinstance(raw_spec, Mapping):
        raise RetentionTimelineValidationError("format_spec must be a JSON object")

    raw_key = raw_spec.get("format_key") or raw_spec.get("format") or default_format_key
    if not raw_key and raw_spec.get("video_id"):
        raw_key = f"ref-{str(raw_spec['video_id']).strip().lower()}"
    if not raw_key:
        raise RetentionTimelineValidationError("format_spec must declare format_key (or format)")
    format_key = normalize_format_key(str(raw_key))

    hook_window_s: float | None = None
    if "hook_window_s" in raw_spec and raw_spec["hook_window_s"] is not None:
        hook_window_s = _require_finite_float(raw_spec["hook_window_s"], field_name="hook_window_s")
    elif isinstance(raw_spec.get("hook"), Mapping):
        hook_block = raw_spec["hook"]
        if "window_s" in hook_block:
            win = hook_block["window_s"]
            if isinstance(win, (list, tuple)) and len(win) == 2:
                start_w = _require_finite_float(win[0], field_name="hook.window_s[0]")
                end_w = _require_finite_float(win[1], field_name="hook.window_s[1]")
                if start_w < 0.0 or end_w <= start_w:
                    raise RetentionTimelineValidationError(
                        "hook.window_s must be [start_s, end_s] with 0 <= start_s < end_s"
                    )
                hook_window_s = end_w - start_w if start_w == 0.0 else end_w
            elif isinstance(win, (int, float)) and not isinstance(win, bool):
                hook_window_s = _require_finite_float(win, field_name="hook.window_s")
            else:
                raise RetentionTimelineValidationError("hook.window_s must be a positive number or [start_s, end_s]")
        elif "hook_window_s" in hook_block and hook_block["hook_window_s"] is not None:
            hook_window_s = _require_finite_float(hook_block["hook_window_s"], field_name="hook.hook_window_s")

    if hook_window_s is None:
        raise RetentionTimelineValidationError(
            "format_spec must explicitly provide hook_window_s (or hook.window_s); no default constant is used"
        )

    opening_window_s: float | None = None
    if raw_spec.get("opening_segment_window_s") is not None:
        opening_window_s = _require_finite_float(
            raw_spec["opening_segment_window_s"], field_name="opening_segment_window_s"
        )
    elif raw_spec.get("opening_window_s") is not None:
        opening_window_s = _require_finite_float(raw_spec["opening_window_s"], field_name="opening_window_s")
    elif isinstance(raw_spec.get("opening_segment"), Mapping):
        open_block = raw_spec["opening_segment"]
        win = open_block.get("window_s")
        if isinstance(win, (list, tuple)) and len(win) == 2:
            start_o = _require_finite_float(win[0], field_name="opening_segment.window_s[0]")
            end_o = _require_finite_float(win[1], field_name="opening_segment.window_s[1]")
            if start_o < 0.0 or end_o <= start_o:
                raise RetentionTimelineValidationError(
                    "opening_segment.window_s must be [start_s, end_s] with 0 <= start_s < end_s"
                )
            opening_window_s = end_o
        elif win is not None:
            opening_window_s = _require_finite_float(win, field_name="opening_segment.window_s")

    metadata = raw_spec.get("spec_metadata")
    spec_meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    if raw_spec.get("video_id") and "reference_video_id" not in spec_meta:
        spec_meta["reference_video_id"] = str(raw_spec["video_id"])

    return RetentionFormatSpec(
        format_key=format_key,
        hook_window_s=hook_window_s,
        opening_segment_window_s=opening_window_s,
        source=source,
        description=str(raw_spec.get("description") or "").strip(),
        spec_metadata=spec_meta,
    )


# ---------------------------------------------------------------------------
# 2. Timeline Events & Authorized Retention Points (Deterministic Mapping)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    """One scene or shot interval on a production timeline (`[start_ms, end_ms)`)."""

    event_id: str
    event_kind: EventKind
    start_ms: int
    end_ms: int
    label: str | None = None
    asset_id: str | None = None
    beat_id: str | None = None

    def __post_init__(self) -> None:
        eid = str(self.event_id or "").strip()
        if not eid or len(eid) > 128:
            raise RetentionTimelineValidationError("event_id must be 1..128 characters")
        if self.event_kind not in ("scene", "shot"):
            raise RetentionTimelineValidationError(f"event_kind must be 'scene' or 'shot', got {self.event_kind!r}")
        s_ms = _require_int(self.start_ms, field_name="start_ms")
        e_ms = _require_int(self.end_ms, field_name="end_ms")
        if s_ms < 0 or e_ms <= s_ms:
            raise RetentionTimelineValidationError(
                f"timeline event {eid!r} must satisfy 0 <= start_ms < end_ms (got {s_ms}..{e_ms})"
            )
        object.__setattr__(self, "event_id", eid)
        object.__setattr__(self, "start_ms", s_ms)
        object.__setattr__(self, "end_ms", e_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_kind": self.event_kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_s": round(self.start_ms / 1000.0, 3),
            "end_s": round(self.end_ms / 1000.0, 3),
            "label": self.label,
            "asset_id": self.asset_id,
            "beat_id": self.beat_id,
        }


@dataclass(frozen=True, slots=True)
class AuthorizedRetentionPointInput:
    """Validated authorized retention sample prior to timeline event mapping."""

    time_ms: int
    time_s: float
    elapsed_ratio: float
    audience_watch_ratio: float
    relative_retention_performance: float | None = None


@dataclass(frozen=True, slots=True)
class MappedRetentionPoint:
    """One authorized retention point stored with its time and mapped timeline event."""

    time_ms: int
    time_s: float
    elapsed_ratio: float
    audience_watch_ratio: float
    relative_retention_performance: float | None
    timeline_event_id: str | None
    timeline_event_kind: EventKind | None
    in_hook_window: bool
    in_opening_segment: bool
    retrieved_at: datetime
    metric_definition: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_ms": self.time_ms,
            "time_s": self.time_s,
            "elapsed_ratio": self.elapsed_ratio,
            "audience_watch_ratio": self.audience_watch_ratio,
            "relative_retention_performance": self.relative_retention_performance,
            "timeline_event_id": self.timeline_event_id,
            "timeline_event_kind": self.timeline_event_kind,
            "in_hook_window": self.in_hook_window,
            "in_opening_segment": self.in_opening_segment,
            "retrieved_at": self.retrieved_at.astimezone(UTC).isoformat(),
            "metric_definition": dict(self.metric_definition),
        }


@dataclass(frozen=True, slots=True)
class WindowRetentionSummary:
    """Aggregated retention summary over the hook window or opening segment."""

    status: RetentionStatus
    window_start_s: float
    window_end_s: float
    configured_window_s: float | None
    derived_from_timeline: bool
    point_count: int
    start_watch_ratio: float | None
    end_watch_ratio: float | None
    mean_watch_ratio: float | None
    min_watch_ratio: float | None
    drop_off_ratio: float | None
    covered_event_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "window_start_s": self.window_start_s,
            "window_end_s": self.window_end_s,
            "configured_window_s": self.configured_window_s,
            "derived_from_timeline": self.derived_from_timeline,
            "point_count": self.point_count,
            "start_watch_ratio": self.start_watch_ratio,
            "end_watch_ratio": self.end_watch_ratio,
            "mean_watch_ratio": self.mean_watch_ratio,
            "min_watch_ratio": self.min_watch_ratio,
            "drop_off_ratio": self.drop_off_ratio,
            "covered_event_ids": list(self.covered_event_ids),
        }


@dataclass(frozen=True, slots=True)
class TimelineEventRetentionSummary:
    """Per-scene / per-shot retention summary mapped from authorized retention points."""

    event_id: str
    event_kind: EventKind
    start_ms: int
    end_ms: int
    start_s: float
    end_s: float
    label: str | None
    asset_id: str | None
    beat_id: str | None
    in_hook_window: bool
    in_opening_segment: bool
    retention_status: RetentionStatus
    point_count: int
    start_watch_ratio: float | None
    end_watch_ratio: float | None
    mean_watch_ratio: float | None
    min_watch_ratio: float | None
    drop_off_ratio: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_kind": self.event_kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_s": self.start_s,
            "end_s": self.end_s,
            "label": self.label,
            "asset_id": self.asset_id,
            "beat_id": self.beat_id,
            "in_hook_window": self.in_hook_window,
            "in_opening_segment": self.in_opening_segment,
            "retention_status": self.retention_status,
            "point_count": self.point_count,
            "start_watch_ratio": self.start_watch_ratio,
            "end_watch_ratio": self.end_watch_ratio,
            "mean_watch_ratio": self.mean_watch_ratio,
            "min_watch_ratio": self.min_watch_ratio,
            "drop_off_ratio": self.drop_off_ratio,
        }


@dataclass(frozen=True, slots=True)
class RetentionTimelineSnapshot:
    """Complete mapped retention-at-timeline-events record for one published video."""

    snapshot_id: str
    tenant_id: uuid.UUID
    external_video_id: str
    publication_id: uuid.UUID | None
    job_id: uuid.UUID | None
    youtube_analytics_record_id: uuid.UUID | None
    format_spec: RetentionFormatSpec
    video_duration_ms: int
    configured_hook_window_s: float
    effective_hook_window_s: float
    opening_segment_window_s: float
    retention_status: RetentionStatus
    source: str
    retrieved_at: datetime
    period_start: date | None
    period_end: date | None
    timeline_events: tuple[TimelineEvent, ...]
    mapped_points: tuple[MappedRetentionPoint, ...]
    hook_summary: WindowRetentionSummary | None
    opening_segment_summary: WindowRetentionSummary | None
    event_summaries: tuple[TimelineEventRetentionSummary, ...]
    schema_version: str = SCHEMA_VERSION
    metric_definitions: dict[str, dict[str, str]] = field(default_factory=metric_definitions_snapshot)

    @property
    def retention_available(self) -> bool:
        return self.retention_status == "available"

    @property
    def point_count(self) -> int:
        return len(self.mapped_points)

    @property
    def hook_retention_ratio(self) -> float | None:
        if self.retention_status != "available" or self.hook_summary is None:
            return None
        return self.hook_summary.end_watch_ratio

    @property
    def opening_segment_retention_ratio(self) -> float | None:
        if self.retention_status != "available" or self.opening_segment_summary is None:
            return None
        return self.opening_segment_summary.end_watch_ratio


def events_from_canonical_timeline(timeline: Timeline) -> tuple[list[TimelineEvent], int]:
    """Extract deterministic scene `TimelineEvent` intervals from a canonical `Timeline`."""
    visuals = timeline.visuals()
    events = [
        TimelineEvent(
            event_id=f"scene_{idx}",
            event_kind="scene",
            start_ms=clip.start_ms,
            end_ms=clip.start_ms + clip.duration_ms,
            label=f"Scene {idx + 1}",
            asset_id=clip.asset_id,
        )
        for idx, clip in enumerate(visuals)
    ]
    return sorted(events, key=lambda e: (e.start_ms, e.end_ms, e.event_id)), timeline.duration_ms


def parse_timeline_events(
    raw_events: Sequence[Mapping[str, Any]],
    *,
    video_duration_ms: int,
) -> list[TimelineEvent]:
    """Validate and deterministically sort explicit scene/shot timeline events against `video_duration_ms`."""
    dur_ms = _require_int(video_duration_ms, field_name="video_duration_ms")
    if dur_ms <= 0:
        raise RetentionTimelineValidationError("video_duration_ms must be > 0")
    if not raw_events:
        raise RetentionTimelineValidationError("timeline_events must contain at least one scene or shot event")

    parsed: list[TimelineEvent] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_events):
        if not isinstance(raw, Mapping):
            raise RetentionTimelineValidationError(f"timeline_events[{idx}] must be an object")

        raw_id = raw.get("event_id") or raw.get("id") or raw.get("shot_id") or raw.get("scene_id")
        if not raw_id:
            raise RetentionTimelineValidationError(f"timeline_events[{idx}] is missing event_id/id/scene_id/shot_id")
        event_id = str(raw_id).strip()
        if event_id in seen_ids:
            raise RetentionTimelineValidationError(f"duplicate timeline event_id: {event_id!r}")
        seen_ids.add(event_id)

        raw_kind = raw.get("event_kind") or raw.get("kind")
        if raw_kind is None:
            raw_kind = (
                "shot"
                if (raw.get("shot_id") or event_id.startswith("shot") or re.fullmatch(r"s\d+", event_id))
                else "scene"
            )
        event_kind = str(raw_kind).strip().lower()
        if event_kind not in ("scene", "shot"):
            raise RetentionTimelineValidationError(
                f"timeline_events[{idx}].event_kind must be 'scene' or 'shot', got {raw_kind!r}"
            )

        if "start_ms" in raw and raw["start_ms"] is not None:
            start_ms = _require_int(raw["start_ms"], field_name=f"timeline_events[{idx}].start_ms")
        elif "start_s" in raw and raw["start_s"] is not None:
            start_s = _require_finite_float(raw["start_s"], field_name=f"timeline_events[{idx}].start_s")
            if start_s < 0.0:
                raise RetentionTimelineValidationError(f"timeline_events[{idx}].start_s must be >= 0")
            start_ms = int(round(start_s * 1000.0))
        else:
            raise RetentionTimelineValidationError(f"timeline_events[{idx}] must specify start_ms or start_s")

        if "end_ms" in raw and raw["end_ms"] is not None:
            end_ms = _require_int(raw["end_ms"], field_name=f"timeline_events[{idx}].end_ms")
        elif "duration_ms" in raw and raw["duration_ms"] is not None:
            duration_ms = _require_int(raw["duration_ms"], field_name=f"timeline_events[{idx}].duration_ms")
            end_ms = start_ms + duration_ms
        elif "end_s" in raw and raw["end_s"] is not None:
            end_s = _require_finite_float(raw["end_s"], field_name=f"timeline_events[{idx}].end_s")
            end_ms = int(round(end_s * 1000.0))
        elif "duration_s" in raw and raw["duration_s"] is not None:
            duration_s = _require_finite_float(raw["duration_s"], field_name=f"timeline_events[{idx}].duration_s")
            end_ms = start_ms + int(round(duration_s * 1000.0))
        else:
            raise RetentionTimelineValidationError(
                f"timeline_events[{idx}] must specify end_ms, duration_ms, end_s, or duration_s"
            )

        if end_ms > dur_ms:
            raise RetentionTimelineValidationError(
                f"timeline event {event_id!r} ends at {end_ms}ms which exceeds video_duration_ms ({dur_ms}ms)"
            )

        parsed.append(
            TimelineEvent(
                event_id=event_id,
                event_kind=event_kind,  # type: ignore[arg-type]
                start_ms=start_ms,
                end_ms=end_ms,
                label=str(raw["label"]).strip() if raw.get("label") is not None else None,
                asset_id=str(raw["asset_id"]).strip() if raw.get("asset_id") is not None else None,
                beat_id=str(raw["beat_id"]).strip() if raw.get("beat_id") is not None else None,
            )
        )

    return sorted(parsed, key=lambda e: (e.start_ms, e.end_ms, e.event_id))


def load_job_timeline_events(
    data_dir: Path,
    *,
    tenant_id: uuid.UUID,
    job: Job,
) -> tuple[list[TimelineEvent], int]:
    """Load scene/shot events from a tenant-owned job dir (`director/09_timing.json` or `timeline.json`)."""
    jdir = job_dir(data_dir, tenant_id, job.id)
    timeline_path = jdir / "timeline.json"
    duration_ms: int | None = None
    canonical_events: list[TimelineEvent] = []

    if timeline_path.is_file():
        try:
            tl = Timeline.model_validate_json(timeline_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RetentionTimelineValidationError(f"failed to parse job timeline.json: {exc}") from exc
        canonical_events, duration_ms = events_from_canonical_timeline(tl)

    # Prefer director TimedShot events when available because they carry exact shot ids (s1, s2, ...).
    for timing_rel in ("director/09_timing.json", "director/11_timing.json", "director/timing.json"):
        timing_path = jdir / timing_rel
        if timing_path.is_file():
            try:
                raw_timing = json.loads(timing_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            shots = raw_timing.get("shots") if isinstance(raw_timing, Mapping) else None
            if isinstance(shots, list) and shots:
                shot_events: list[TimelineEvent] = []
                max_end = 0
                for idx, s in enumerate(shots):
                    if not isinstance(s, Mapping):
                        continue
                    s_id = str(s.get("shot") or s.get("id") or f"s{idx + 1}")
                    s_start = _require_int(s.get("start_ms"), field_name=f"shots[{idx}].start_ms")
                    s_dur = _require_int(s.get("duration_ms"), field_name=f"shots[{idx}].duration_ms")
                    s_end = s_start + s_dur
                    max_end = max(max_end, s_end)
                    shot_events.append(
                        TimelineEvent(
                            event_id=s_id,
                            event_kind="shot",
                            start_ms=s_start,
                            end_ms=s_end,
                            label=f"Shot {s_id}",
                            beat_id=str(s["beat"]) if s.get("beat") is not None else None,
                        )
                    )
                if shot_events:
                    resolved_dur = duration_ms or max_end
                    if resolved_dur < max_end:
                        resolved_dur = max_end
                    return sorted(shot_events, key=lambda e: (e.start_ms, e.end_ms, e.event_id)), resolved_dur

    if canonical_events and duration_ms is not None:
        return canonical_events, duration_ms

    if duration_ms is None and isinstance(job.result, Mapping):
        duration_ms = _extract_duration_ms(job.result)

    raise RetentionTimelineValidationError(
        f"job {job.id} has no timeline.json or director timing artifacts; supply timeline or timeline_events explicitly"
    )


def normalize_retention_points(
    raw_points: Sequence[Mapping[str, Any]] | None,
    *,
    video_duration_ms: int,
) -> list[AuthorizedRetentionPointInput] | None:
    """Validate authorized retention points and reject any point with time < 0 or beyond `video_duration_ms`.

    Returns `None` when `raw_points` is `None` or empty (representing an unavailable retention curve).
    """
    dur_ms = _require_int(video_duration_ms, field_name="video_duration_ms")
    if dur_ms <= 0:
        raise RetentionTimelineValidationError("video_duration_ms must be > 0")
    if raw_points is None:
        return None
    if len(raw_points) == 0:
        return None

    dur_s = dur_ms / 1000.0
    points: list[AuthorizedRetentionPointInput] = []
    for idx, raw in enumerate(raw_points):
        if not isinstance(raw, Mapping):
            raise RetentionTimelineValidationError(f"retention_curve[{idx}] must be an object")

        has_time_ms = raw.get("time_ms") is not None
        has_time_s = raw.get("time_s") is not None
        has_ratio = raw.get("elapsed_ratio") is not None
        if not (has_time_ms or has_time_s or has_ratio):
            raise RetentionTimelineValidationError(
                f"retention_curve[{idx}] must specify time_ms, time_s, or elapsed_ratio"
            )

        time_ms: int
        time_s: float
        elapsed_ratio: float

        if has_time_ms:
            time_ms = _require_int(raw["time_ms"], field_name=f"retention_curve[{idx}].time_ms")
            if time_ms < 0:
                raise RetentionTimelineValidationError(f"retention_curve[{idx}].time_ms ({time_ms}ms) must be >= 0")
            if time_ms > dur_ms:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].time_ms ({time_ms}ms) exceeds video duration ({dur_ms}ms)"
                )
            time_s = round(time_ms / 1000.0, 6)
            elapsed_ratio = round(time_ms / dur_ms, 6)
        elif has_time_s:
            raw_t_s = _require_finite_float(raw["time_s"], field_name=f"retention_curve[{idx}].time_s")
            if raw_t_s < 0.0:
                raise RetentionTimelineValidationError(f"retention_curve[{idx}].time_s ({raw_t_s}s) must be >= 0")
            if raw_t_s > dur_s + 1e-9:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].time_s ({raw_t_s}s) exceeds video duration ({dur_s}s)"
                )
            time_ms = int(round(raw_t_s * 1000.0))
            if time_ms > dur_ms:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].time_s ({raw_t_s}s -> {time_ms}ms) exceeds video duration ({dur_ms}ms)"
                )
            time_s = round(raw_t_s, 6)
            elapsed_ratio = round(time_ms / dur_ms, 6)
        else:
            raw_ratio = _require_finite_float(raw["elapsed_ratio"], field_name=f"retention_curve[{idx}].elapsed_ratio")
            if raw_ratio < 0.0:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].elapsed_ratio ({raw_ratio}) must be >= 0.0"
                )
            if raw_ratio > 1.0:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].elapsed_ratio ({raw_ratio}) exceeds 1.0 (beyond video duration)"
                )
            time_ms = int(round(raw_ratio * dur_ms))
            if time_ms > dur_ms:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}] mapped time ({time_ms}ms) exceeds video duration ({dur_ms}ms)"
                )
            time_s = round(time_ms / 1000.0, 6)
            elapsed_ratio = round(raw_ratio, 6)

        # Validate elapsed_ratio when supplied alongside time_ms/time_s so out-of-range ratios never slip through.
        if has_ratio and (has_time_ms or has_time_s):
            extra_ratio = _require_finite_float(
                raw["elapsed_ratio"], field_name=f"retention_curve[{idx}].elapsed_ratio"
            )
            if extra_ratio < 0.0 or extra_ratio > 1.0:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].elapsed_ratio ({extra_ratio}) must be between 0.0 and 1.0"
                )
            elapsed_ratio = round(extra_ratio, 6)

        watch_ratio = _require_finite_float(
            raw.get("audience_watch_ratio"),
            field_name=f"retention_curve[{idx}].audience_watch_ratio",
        )
        if watch_ratio < 0.0:
            raise RetentionTimelineValidationError(
                f"retention_curve[{idx}].audience_watch_ratio ({watch_ratio}) must be >= 0.0"
            )

        rel_perf: float | None = None
        if raw.get("relative_retention_performance") is not None:
            rel_val = _require_finite_float(
                raw["relative_retention_performance"],
                field_name=f"retention_curve[{idx}].relative_retention_performance",
            )
            if not 0.0 <= rel_val <= 1.0:
                raise RetentionTimelineValidationError(
                    f"retention_curve[{idx}].relative_retention_performance ({rel_val}) must be in [0.0, 1.0]"
                )
            rel_perf = round(rel_val, 6)

        points.append(
            AuthorizedRetentionPointInput(
                time_ms=time_ms,
                time_s=time_s,
                elapsed_ratio=elapsed_ratio,
                audience_watch_ratio=round(watch_ratio, 6),
                relative_retention_performance=rel_perf,
            )
        )

    return sorted(points, key=lambda p: (p.time_ms, p.elapsed_ratio, p.audience_watch_ratio))


def map_time_to_timeline_event(
    time_ms: int,
    events: Sequence[TimelineEvent],
) -> TimelineEvent | None:
    """Deterministically map `time_ms` to the covering `TimelineEvent`.

    Rules:
    1. Half-open coverage `start_ms <= time_ms < end_ms` takes precedence so cut boundaries always belong
       uniquely to the incoming event.
    2. Exact-end boundary `start_ms <= time_ms == end_ms` is used only when no half-open event covers `time_ms`
       (e.g., at `time_ms == video_duration_ms` on the terminal event).
    3. Overlapping candidates break ties deterministically by:
       shot before scene, shortest duration, earliest start_ms, lexicographically smallest event_id.
    """
    primary = [e for e in events if e.start_ms <= time_ms < e.end_ms]
    candidates = primary or [e for e in events if e.start_ms <= time_ms == e.end_ms]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda e: (0 if e.event_kind == "shot" else 1, e.end_ms - e.start_ms, e.start_ms, e.event_id),
    )


def _summarize_window(
    points: Sequence[MappedRetentionPoint],
    *,
    window_start_s: float,
    window_end_s: float,
    configured_window_s: float | None,
    derived_from_timeline: bool,
) -> WindowRetentionSummary:
    if not points:
        return WindowRetentionSummary(
            status="unavailable",
            window_start_s=window_start_s,
            window_end_s=window_end_s,
            configured_window_s=configured_window_s,
            derived_from_timeline=derived_from_timeline,
            point_count=0,
            start_watch_ratio=None,
            end_watch_ratio=None,
            mean_watch_ratio=None,
            min_watch_ratio=None,
            drop_off_ratio=None,
            covered_event_ids=(),
        )
    ratios = [p.audience_watch_ratio for p in points]
    seen_events: list[str] = []
    for p in points:
        if p.timeline_event_id is not None and p.timeline_event_id not in seen_events:
            seen_events.append(p.timeline_event_id)
    return WindowRetentionSummary(
        status="available",
        window_start_s=window_start_s,
        window_end_s=window_end_s,
        configured_window_s=configured_window_s,
        derived_from_timeline=derived_from_timeline,
        point_count=len(points),
        start_watch_ratio=ratios[0],
        end_watch_ratio=ratios[-1],
        mean_watch_ratio=round(sum(ratios) / len(ratios), 6),
        min_watch_ratio=min(ratios),
        drop_off_ratio=round(ratios[0] - ratios[-1], 6),
        covered_event_ids=tuple(seen_events),
    )


def map_retention_to_timeline(
    *,
    tenant_id: uuid.UUID,
    external_video_id: str,
    video_duration_ms: int,
    timeline_events: Sequence[TimelineEvent],
    format_spec: RetentionFormatSpec,
    raw_retention_points: Sequence[Mapping[str, Any]] | None,
    retrieved_at: datetime,
    source: str = "youtube_analytics_v2",
    publication_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    youtube_analytics_record_id: uuid.UUID | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    snapshot_id: str | None = None,
) -> RetentionTimelineSnapshot:
    """Deterministically map authorized retention points onto timeline events and compute hook/opening retention.

    If `raw_retention_points` is `None` or empty, produces an explicit `retention_status="unavailable"` snapshot
    with `None` ratios (never zero) while retaining `retrieved_at` and canonical `metric_definitions`.
    """
    ext_vid = str(external_video_id or "").strip()
    if not ext_vid or len(ext_vid) > 128:
        raise RetentionTimelineValidationError("external_video_id must be 1..128 characters")
    dur_ms = _require_int(video_duration_ms, field_name="video_duration_ms")
    if dur_ms <= 0:
        raise RetentionTimelineValidationError("video_duration_ms must be > 0")
    if not timeline_events:
        raise RetentionTimelineValidationError("timeline_events must contain at least one event")

    sorted_events = tuple(sorted(timeline_events, key=lambda e: (e.start_ms, e.end_ms, e.event_id)))
    for ev in sorted_events:
        if ev.end_ms > dur_ms:
            raise RetentionTimelineValidationError(
                f"timeline event {ev.event_id!r} ends at {ev.end_ms}ms which exceeds video_duration_ms ({dur_ms}ms)"
            )

    ts = _require_aware_utc(retrieved_at)
    normalized_points = normalize_retention_points(raw_retention_points, video_duration_ms=dur_ms)

    configured_hook_s = format_spec.hook_window_s
    effective_hook_ms = min(int(round(configured_hook_s * 1000.0)), dur_ms)
    effective_hook_s = round(effective_hook_ms / 1000.0, 3)

    if format_spec.opening_segment_window_s is not None:
        opening_ms = min(int(round(format_spec.opening_segment_window_s * 1000.0)), dur_ms)
        opening_derived = False
    else:
        hook_covering_events = [e for e in sorted_events if e.start_ms < effective_hook_ms and e.end_ms > 0]
        if hook_covering_events:
            opening_ms = min(max(e.end_ms for e in hook_covering_events), dur_ms)
            opening_derived = True
        else:
            opening_ms = effective_hook_ms
            opening_derived = True
    opening_s = round(opening_ms / 1000.0, 3)

    point_metric_def = RETENTION_METRIC_DEFINITIONS["audience_watch_ratio"].to_dict()
    defs_snapshot = metric_definitions_snapshot()

    if normalized_points is None:
        event_summaries = tuple(
            TimelineEventRetentionSummary(
                event_id=ev.event_id,
                event_kind=ev.event_kind,
                start_ms=ev.start_ms,
                end_ms=ev.end_ms,
                start_s=round(ev.start_ms / 1000.0, 3),
                end_s=round(ev.end_ms / 1000.0, 3),
                label=ev.label,
                asset_id=ev.asset_id,
                beat_id=ev.beat_id,
                in_hook_window=ev.start_ms < effective_hook_ms,
                in_opening_segment=ev.start_ms < opening_ms,
                retention_status="unavailable",
                point_count=0,
                start_watch_ratio=None,
                end_watch_ratio=None,
                mean_watch_ratio=None,
                min_watch_ratio=None,
                drop_off_ratio=None,
            )
            for ev in sorted_events
        )
        return RetentionTimelineSnapshot(
            snapshot_id=snapshot_id or str(uuid.uuid4()),
            tenant_id=tenant_id,
            external_video_id=ext_vid,
            publication_id=publication_id,
            job_id=job_id,
            youtube_analytics_record_id=youtube_analytics_record_id,
            format_spec=format_spec,
            video_duration_ms=dur_ms,
            configured_hook_window_s=configured_hook_s,
            effective_hook_window_s=effective_hook_s,
            opening_segment_window_s=opening_s,
            retention_status="unavailable",
            source=str(source or "youtube_analytics_v2").strip()[:64],
            retrieved_at=ts,
            period_start=period_start,
            period_end=period_end,
            timeline_events=sorted_events,
            mapped_points=(),
            hook_summary=None,
            opening_segment_summary=None,
            event_summaries=event_summaries,
            schema_version=SCHEMA_VERSION,
            metric_definitions=defs_snapshot,
        )

    mapped_list: list[MappedRetentionPoint] = []
    by_event: dict[str, list[MappedRetentionPoint]] = {ev.event_id: [] for ev in sorted_events}

    for pt in normalized_points:
        ev = map_time_to_timeline_event(pt.time_ms, sorted_events)
        mp = MappedRetentionPoint(
            time_ms=pt.time_ms,
            time_s=pt.time_s,
            elapsed_ratio=pt.elapsed_ratio,
            audience_watch_ratio=pt.audience_watch_ratio,
            relative_retention_performance=pt.relative_retention_performance,
            timeline_event_id=ev.event_id if ev is not None else None,
            timeline_event_kind=ev.event_kind if ev is not None else None,
            in_hook_window=pt.time_ms <= effective_hook_ms,
            in_opening_segment=pt.time_ms <= opening_ms,
            retrieved_at=ts,
            metric_definition=point_metric_def,
        )
        mapped_list.append(mp)
        if ev is not None:
            by_event[ev.event_id].append(mp)

    hook_points = [p for p in mapped_list if p.in_hook_window]
    opening_points = [p for p in mapped_list if p.in_opening_segment]

    hook_summary = _summarize_window(
        hook_points,
        window_start_s=0.0,
        window_end_s=effective_hook_s,
        configured_window_s=configured_hook_s,
        derived_from_timeline=False,
    )
    opening_summary = _summarize_window(
        opening_points,
        window_start_s=0.0,
        window_end_s=opening_s,
        configured_window_s=format_spec.opening_segment_window_s,
        derived_from_timeline=opening_derived,
    )

    event_summaries_list: list[TimelineEventRetentionSummary] = []
    for ev in sorted_events:
        ev_pts = by_event[ev.event_id]
        if ev_pts:
            ratios = [p.audience_watch_ratio for p in ev_pts]
            event_summaries_list.append(
                TimelineEventRetentionSummary(
                    event_id=ev.event_id,
                    event_kind=ev.event_kind,
                    start_ms=ev.start_ms,
                    end_ms=ev.end_ms,
                    start_s=round(ev.start_ms / 1000.0, 3),
                    end_s=round(ev.end_ms / 1000.0, 3),
                    label=ev.label,
                    asset_id=ev.asset_id,
                    beat_id=ev.beat_id,
                    in_hook_window=ev.start_ms < effective_hook_ms,
                    in_opening_segment=ev.start_ms < opening_ms,
                    retention_status="available",
                    point_count=len(ev_pts),
                    start_watch_ratio=ratios[0],
                    end_watch_ratio=ratios[-1],
                    mean_watch_ratio=round(sum(ratios) / len(ratios), 6),
                    min_watch_ratio=min(ratios),
                    drop_off_ratio=round(ratios[0] - ratios[-1], 6),
                )
            )
        else:
            event_summaries_list.append(
                TimelineEventRetentionSummary(
                    event_id=ev.event_id,
                    event_kind=ev.event_kind,
                    start_ms=ev.start_ms,
                    end_ms=ev.end_ms,
                    start_s=round(ev.start_ms / 1000.0, 3),
                    end_s=round(ev.end_ms / 1000.0, 3),
                    label=ev.label,
                    asset_id=ev.asset_id,
                    beat_id=ev.beat_id,
                    in_hook_window=ev.start_ms < effective_hook_ms,
                    in_opening_segment=ev.start_ms < opening_ms,
                    retention_status="unavailable",
                    point_count=0,
                    start_watch_ratio=None,
                    end_watch_ratio=None,
                    mean_watch_ratio=None,
                    min_watch_ratio=None,
                    drop_off_ratio=None,
                )
            )

    return RetentionTimelineSnapshot(
        snapshot_id=snapshot_id or str(uuid.uuid4()),
        tenant_id=tenant_id,
        external_video_id=ext_vid,
        publication_id=publication_id,
        job_id=job_id,
        youtube_analytics_record_id=youtube_analytics_record_id,
        format_spec=format_spec,
        video_duration_ms=dur_ms,
        configured_hook_window_s=configured_hook_s,
        effective_hook_window_s=effective_hook_s,
        opening_segment_window_s=opening_s,
        retention_status="available",
        source=str(source or "youtube_analytics_v2").strip()[:64],
        retrieved_at=ts,
        period_start=period_start,
        period_end=period_end,
        timeline_events=sorted_events,
        mapped_points=tuple(mapped_list),
        hook_summary=hook_summary,
        opening_segment_summary=opening_summary,
        event_summaries=tuple(event_summaries_list),
        schema_version=SCHEMA_VERSION,
        metric_definitions=defs_snapshot,
    )


# ---------------------------------------------------------------------------
# 3. Serialization & Postgres-Backed Service Layer
# ---------------------------------------------------------------------------


def format_spec_row_to_dict(row: RetentionFormatSpecRow) -> dict[str, Any]:
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
    updated = row.updated_at if row.updated_at.tzinfo else row.updated_at.replace(tzinfo=UTC)
    return {
        "id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "format_key": row.format_key,
        "hook_window_s": float(row.hook_window_s),
        "opening_segment_window_s": (
            float(row.opening_segment_window_s) if row.opening_segment_window_s is not None else None
        ),
        "description": row.description,
        "spec_metadata": dict(row.spec_metadata or {}),
        "spec_version": FORMAT_SPEC_SCHEMA_VERSION,
        "created_at": created.astimezone(UTC).isoformat(),
        "updated_at": updated.astimezone(UTC).isoformat(),
    }


def snapshot_to_dict(snapshot: RetentionTimelineSnapshot) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot.snapshot_id,
        "tenant_id": str(snapshot.tenant_id),
        "external_video_id": snapshot.external_video_id,
        "publication_id": str(snapshot.publication_id) if snapshot.publication_id is not None else None,
        "job_id": str(snapshot.job_id) if snapshot.job_id is not None else None,
        "youtube_analytics_record_id": (
            str(snapshot.youtube_analytics_record_id) if snapshot.youtube_analytics_record_id is not None else None
        ),
        "format_key": snapshot.format_spec.format_key,
        "format_spec": snapshot.format_spec.to_dict(),
        "video_duration_ms": snapshot.video_duration_ms,
        "video_duration_s": round(snapshot.video_duration_ms / 1000.0, 3),
        "configured_hook_window_s": snapshot.configured_hook_window_s,
        "effective_hook_window_s": snapshot.effective_hook_window_s,
        "opening_segment_window_s": snapshot.opening_segment_window_s,
        "retention_status": snapshot.retention_status,
        "retention_available": snapshot.retention_available,
        "source": snapshot.source,
        "retrieved_at": snapshot.retrieved_at.astimezone(UTC).isoformat(),
        "period_start": snapshot.period_start.isoformat() if snapshot.period_start is not None else None,
        "period_end": snapshot.period_end.isoformat() if snapshot.period_end is not None else None,
        "point_count": snapshot.point_count,
        "hook_retention_ratio": snapshot.hook_retention_ratio,
        "opening_segment_retention_ratio": snapshot.opening_segment_retention_ratio,
        "hook_summary": snapshot.hook_summary.to_dict() if snapshot.hook_summary is not None else None,
        "opening_segment_summary": (
            snapshot.opening_segment_summary.to_dict() if snapshot.opening_segment_summary is not None else None
        ),
        "timeline_events": [e.to_dict() for e in snapshot.timeline_events],
        "event_summaries": [s.to_dict() for s in snapshot.event_summaries],
        "mapped_points": [p.to_dict() for p in snapshot.mapped_points],
        "schema_version": snapshot.schema_version,
        "metric_definitions": dict(snapshot.metric_definitions),
    }


def _row_to_snapshot_dict(
    row: RetentionTimelineSnapshotRow,
    point_rows: Sequence[RetentionTimelinePointRow] | None = None,
) -> dict[str, Any]:
    retrieved = row.retrieved_at if row.retrieved_at.tzinfo else row.retrieved_at.replace(tzinfo=UTC)
    if point_rows is not None:
        points_list = [
            {
                "time_ms": int(pt.time_ms),
                "time_s": float(pt.time_s),
                "elapsed_ratio": float(pt.elapsed_ratio),
                "audience_watch_ratio": float(pt.audience_watch_ratio),
                "relative_retention_performance": (
                    float(pt.relative_retention_performance) if pt.relative_retention_performance is not None else None
                ),
                "timeline_event_id": pt.timeline_event_id,
                "timeline_event_kind": pt.timeline_event_kind,
                "in_hook_window": bool(pt.in_hook_window),
                "in_opening_segment": bool(pt.in_opening_segment),
                "retrieved_at": (pt.retrieved_at if pt.retrieved_at.tzinfo else pt.retrieved_at.replace(tzinfo=UTC))
                .astimezone(UTC)
                .isoformat(),
                "metric_definition": dict(pt.metric_definition),
            }
            for pt in point_rows
        ]
    else:
        points_list = list(row.mapped_points or [])

    return {
        "snapshot_id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "external_video_id": row.external_video_id,
        "publication_id": str(row.publication_id) if row.publication_id is not None else None,
        "job_id": str(row.job_id) if row.job_id is not None else None,
        "youtube_analytics_record_id": (
            str(row.youtube_analytics_record_id) if row.youtube_analytics_record_id is not None else None
        ),
        "format_key": row.format_key,
        "format_spec": dict(row.format_spec),
        "video_duration_ms": int(row.video_duration_ms),
        "video_duration_s": round(int(row.video_duration_ms) / 1000.0, 3),
        "configured_hook_window_s": float(row.configured_hook_window_s),
        "effective_hook_window_s": float(row.effective_hook_window_s),
        "opening_segment_window_s": float(row.opening_segment_window_s),
        "retention_status": row.retention_status,
        "retention_available": row.retention_status == "available",
        "source": row.source,
        "retrieved_at": retrieved.astimezone(UTC).isoformat(),
        "period_start": row.period_start.isoformat() if row.period_start is not None else None,
        "period_end": row.period_end.isoformat() if row.period_end is not None else None,
        "point_count": int(row.point_count),
        "hook_retention_ratio": float(row.hook_retention_ratio) if row.hook_retention_ratio is not None else None,
        "opening_segment_retention_ratio": (
            float(row.opening_segment_retention_ratio) if row.opening_segment_retention_ratio is not None else None
        ),
        "hook_summary": dict(row.hook_summary) if row.hook_summary is not None else None,
        "opening_segment_summary": (
            dict(row.opening_segment_summary) if row.opening_segment_summary is not None else None
        ),
        "timeline_events": list(row.timeline_events or []),
        "event_summaries": list(row.event_summaries or []),
        "mapped_points": points_list,
        "schema_version": row.schema_version,
        "metric_definitions": dict(row.metric_definitions),
    }


def upsert_format_spec_db(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    format_key: str,
    hook_window_s: float,
    opening_segment_window_s: float | None = None,
    description: str = "",
    spec_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or update a tenant-scoped per-format retention spec."""
    spec = RetentionFormatSpec(
        format_key=format_key,
        hook_window_s=hook_window_s,
        opening_segment_window_s=opening_segment_window_s,
        source="tenant_format_spec",
        description=description.strip(),
        spec_metadata=dict(spec_metadata) if spec_metadata else {},
    )
    now = utcnow()
    existing = db.execute(
        select(RetentionFormatSpecRow).where(
            RetentionFormatSpecRow.tenant_id == tenant_id,
            RetentionFormatSpecRow.format_key == spec.format_key,
        )
    ).scalar_one_or_none()
    if existing is None:
        row = RetentionFormatSpecRow(
            tenant_id=tenant_id,
            format_key=spec.format_key,
            hook_window_s=spec.hook_window_s,
            opening_segment_window_s=spec.opening_segment_window_s,
            description=spec.description,
            spec_metadata=dict(spec.spec_metadata),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        return format_spec_row_to_dict(row)

    existing.hook_window_s = spec.hook_window_s
    existing.opening_segment_window_s = spec.opening_segment_window_s
    existing.description = spec.description
    existing.spec_metadata = dict(spec.spec_metadata)
    existing.updated_at = now
    db.flush()
    return format_spec_row_to_dict(existing)


def list_format_specs_db(db: Session, *, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """List all tenant-owned per-format retention specs ordered by `format_key`."""
    rows = (
        db.execute(
            select(RetentionFormatSpecRow)
            .where(RetentionFormatSpecRow.tenant_id == tenant_id)
            .order_by(RetentionFormatSpecRow.format_key.asc())
        )
        .scalars()
        .all()
    )
    return [format_spec_row_to_dict(r) for r in rows]


def get_format_spec_db(db: Session, *, tenant_id: uuid.UUID, format_key: str) -> dict[str, Any]:
    """Fetch one tenant-owned per-format retention spec (404 if missing or cross-tenant)."""
    key = normalize_format_key(format_key)
    row = db.execute(
        select(RetentionFormatSpecRow).where(
            RetentionFormatSpecRow.tenant_id == tenant_id,
            RetentionFormatSpecRow.format_key == key,
        )
    ).scalar_one_or_none()
    if row is None:
        raise RetentionTimelineNotFoundError(f"Retention format spec {key!r} not found")
    return format_spec_row_to_dict(row)


def delete_format_spec_db(db: Session, *, tenant_id: uuid.UUID, format_key: str) -> None:
    """Delete one tenant-owned per-format retention spec (404 if missing or cross-tenant)."""
    key = normalize_format_key(format_key)
    row = db.execute(
        select(RetentionFormatSpecRow).where(
            RetentionFormatSpecRow.tenant_id == tenant_id,
            RetentionFormatSpecRow.format_key == key,
        )
    ).scalar_one_or_none()
    if row is None:
        raise RetentionTimelineNotFoundError(f"Retention format spec {key!r} not found")
    db.delete(row)
    db.flush()


def _resolve_format_spec_db(
    db: Session,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    format_spec_in: Mapping[str, Any] | None = None,
    format_key: str | None = None,
    intel_format_spec_id: str | None = None,
) -> RetentionFormatSpec:
    if format_spec_in is not None:
        return extract_format_spec(
            format_spec_in,
            default_format_key=format_key,
            source="inline_format_spec",
        )

    if intel_format_spec_id is not None:
        loaded = intel_format_spec.load_format_spec(settings.data_dir, tenant_id, intel_format_spec_id)
        if not loaded:
            raise RetentionTimelineNotFoundError(f"Intel format spec {intel_format_spec_id!r} not found")
        return extract_format_spec(
            loaded,
            default_format_key=format_key,
            source="intel_format_spec",
        )

    if format_key is not None:
        key = normalize_format_key(format_key)
        row = db.execute(
            select(RetentionFormatSpecRow).where(
                RetentionFormatSpecRow.tenant_id == tenant_id,
                RetentionFormatSpecRow.format_key == key,
            )
        ).scalar_one_or_none()
        if row is None:
            raise RetentionTimelineNotFoundError(
                f"Retention format spec {key!r} not found; configure it first or supply format_spec"
            )
        return RetentionFormatSpec(
            format_key=row.format_key,
            hook_window_s=float(row.hook_window_s),
            opening_segment_window_s=(
                float(row.opening_segment_window_s) if row.opening_segment_window_s is not None else None
            ),
            source="tenant_format_spec",
            description=row.description,
            spec_metadata=dict(row.spec_metadata or {}),
        )

    raise RetentionTimelineValidationError(
        "format_spec, format_key, or intel_format_spec_id is required; "
        "hook window is a per-format setting, not a constant"
    )


def map_and_store_retention_timeline_db(
    db: Session,
    settings: Settings,
    *,
    tenant_id: uuid.UUID,
    youtube_analytics_record_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    publication_id: uuid.UUID | None = None,
    external_video_id: str | None = None,
    format_spec_in: Mapping[str, Any] | None = None,
    format_key: str | None = None,
    intel_format_spec_id: str | None = None,
    timeline_dict: Mapping[str, Any] | None = None,
    timeline_events_in: Sequence[Mapping[str, Any]] | None = None,
    video_duration_ms: int | None = None,
    retention_curve_in: Sequence[Mapping[str, Any]] | None = None,
    retention_curve_provided: bool = False,
    retrieved_at: datetime | str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Map authorized retention points onto timeline events and persist the snapshot + per-point rows."""
    yt_row: YouTubeVideoAnalytics | None = None
    if youtube_analytics_record_id is not None:
        yt_row = db.execute(
            select(YouTubeVideoAnalytics).where(
                YouTubeVideoAnalytics.id == youtube_analytics_record_id,
                YouTubeVideoAnalytics.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if yt_row is None:
            raise RetentionTimelineNotFoundError(f"YouTube analytics record {youtube_analytics_record_id} not found")

    resolved_pub_id = publication_id or (yt_row.publication_id if yt_row is not None else None)
    if resolved_pub_id is not None:
        pub_row = db.execute(
            select(Publication).where(
                Publication.id == resolved_pub_id,
                Publication.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        if pub_row is None:
            raise RetentionTimelineNotFoundError(f"Publication {resolved_pub_id} not found")
        if external_video_id is None and pub_row.external_video_id:
            external_video_id = pub_row.external_video_id
        if job_id is None and pub_row.job_id is not None:
            job_id = pub_row.job_id

    resolved_job_id = job_id or (yt_row.job_id if yt_row is not None else None)
    job_row: Job | None = None
    if resolved_job_id is not None:
        job_row = db.execute(
            select(Job).where(Job.id == resolved_job_id, Job.tenant_id == tenant_id)
        ).scalar_one_or_none()
        if job_row is None:
            raise RetentionTimelineNotFoundError(f"Job {resolved_job_id} not found")

    if external_video_id is None and yt_row is not None:
        external_video_id = yt_row.external_video_id
    if not external_video_id:
        raise RetentionTimelineValidationError(
            "external_video_id is required (or supply youtube_analytics_record_id / publication_id)"
        )

    effective_format_key = format_key or (
        yt_row.video_format
        if (yt_row is not None and format_spec_in is None and intel_format_spec_id is None)
        else None
    )
    resolved_spec = _resolve_format_spec_db(
        db,
        settings,
        tenant_id=tenant_id,
        format_spec_in=format_spec_in,
        format_key=effective_format_key,
        intel_format_spec_id=intel_format_spec_id,
    )

    # Resolve timeline events and video duration.
    events: list[TimelineEvent]
    resolved_dur_ms: int
    if timeline_dict is not None:
        try:
            tl = Timeline.model_validate(timeline_dict)
        except Exception as exc:  # noqa: BLE001
            raise RetentionTimelineValidationError(f"invalid timeline payload: {exc}") from exc
        events, resolved_dur_ms = events_from_canonical_timeline(tl)
        if video_duration_ms is not None and video_duration_ms != resolved_dur_ms:
            raise RetentionTimelineValidationError(
                f"video_duration_ms ({video_duration_ms}) does not match timeline.duration_ms ({resolved_dur_ms})"
            )
    elif timeline_events_in is not None:
        dur = video_duration_ms
        if dur is None and job_row is not None and isinstance(job_row.result, Mapping):
            dur = _extract_duration_ms(job_row.result)
        if dur is None:
            raise RetentionTimelineValidationError(
                "video_duration_ms is required when supplying timeline_events directly"
            )
        events = parse_timeline_events(timeline_events_in, video_duration_ms=dur)
        resolved_dur_ms = dur
    elif job_row is not None:
        events, resolved_dur_ms = load_job_timeline_events(
            settings.data_dir,
            tenant_id=tenant_id,
            job=job_row,
        )
        if video_duration_ms is not None:
            if video_duration_ms <= 0:
                raise RetentionTimelineValidationError("video_duration_ms must be > 0")
            resolved_dur_ms = video_duration_ms
    else:
        raise RetentionTimelineValidationError(
            "timeline, timeline_events, or a job_id with timeline artifacts is required"
        )

    # Resolve retention points + retrieval timestamp + period window.
    if retention_curve_provided:
        raw_curve = retention_curve_in
    elif yt_row is not None:
        raw_curve = yt_row.retention_curve
    else:
        raw_curve = None

    if retrieved_at is not None:
        ts = _require_aware_utc(retrieved_at)
    elif yt_row is not None:
        ts = _require_aware_utc(
            yt_row.retrieved_at if yt_row.retrieved_at.tzinfo else yt_row.retrieved_at.replace(tzinfo=UTC)
        )
    else:
        ts = utcnow().astimezone(UTC)

    p_start = period_start or (yt_row.period_start if yt_row is not None else None)
    p_end = period_end or (yt_row.period_end if yt_row is not None else None)
    if p_start is not None and p_end is not None and p_start > p_end:
        raise RetentionTimelineValidationError("period_start must be <= period_end")

    # Idempotently upsert when remapping the same (tenant_id, youtube_analytics_record_id, format_key).
    existing_row: RetentionTimelineSnapshotRow | None = None
    if yt_row is not None:
        existing_row = db.execute(
            select(RetentionTimelineSnapshotRow).where(
                RetentionTimelineSnapshotRow.tenant_id == tenant_id,
                RetentionTimelineSnapshotRow.youtube_analytics_record_id == yt_row.id,
                RetentionTimelineSnapshotRow.format_key == resolved_spec.format_key,
            )
        ).scalar_one_or_none()

    snapshot = map_retention_to_timeline(
        tenant_id=tenant_id,
        external_video_id=external_video_id,
        video_duration_ms=resolved_dur_ms,
        timeline_events=events,
        format_spec=resolved_spec,
        raw_retention_points=raw_curve,
        retrieved_at=ts,
        source=source or ("youtube_analytics_v2" if yt_row is not None else "authorized_fixture"),
        publication_id=resolved_pub_id,
        job_id=resolved_job_id,
        youtube_analytics_record_id=yt_row.id if yt_row is not None else None,
        period_start=p_start,
        period_end=p_end,
        snapshot_id=str(existing_row.id) if existing_row is not None else None,
    )

    now = utcnow()
    if existing_row is None:
        row = RetentionTimelineSnapshotRow(
            id=uuid.UUID(snapshot.snapshot_id),
            tenant_id=tenant_id,
            external_video_id=snapshot.external_video_id,
            publication_id=snapshot.publication_id,
            job_id=snapshot.job_id,
            youtube_analytics_record_id=snapshot.youtube_analytics_record_id,
            format_key=snapshot.format_spec.format_key,
            configured_hook_window_s=snapshot.configured_hook_window_s,
            effective_hook_window_s=snapshot.effective_hook_window_s,
            opening_segment_window_s=snapshot.opening_segment_window_s,
            video_duration_ms=snapshot.video_duration_ms,
            retention_status=snapshot.retention_status,
            source=snapshot.source,
            retrieved_at=snapshot.retrieved_at,
            period_start=snapshot.period_start,
            period_end=snapshot.period_end,
            point_count=snapshot.point_count,
            hook_retention_ratio=snapshot.hook_retention_ratio,
            opening_segment_retention_ratio=snapshot.opening_segment_retention_ratio,
            format_spec=snapshot.format_spec.to_dict(),
            timeline_events=[e.to_dict() for e in snapshot.timeline_events],
            mapped_points=[p.to_dict() for p in snapshot.mapped_points],
            hook_summary=snapshot.hook_summary.to_dict() if snapshot.hook_summary is not None else None,
            opening_segment_summary=(
                snapshot.opening_segment_summary.to_dict() if snapshot.opening_segment_summary is not None else None
            ),
            event_summaries=[s.to_dict() for s in snapshot.event_summaries],
            schema_version=snapshot.schema_version,
            metric_definitions=dict(snapshot.metric_definitions),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
    else:
        row = existing_row
        row.external_video_id = snapshot.external_video_id
        row.publication_id = snapshot.publication_id
        row.job_id = snapshot.job_id
        row.configured_hook_window_s = snapshot.configured_hook_window_s
        row.effective_hook_window_s = snapshot.effective_hook_window_s
        row.opening_segment_window_s = snapshot.opening_segment_window_s
        row.video_duration_ms = snapshot.video_duration_ms
        row.retention_status = snapshot.retention_status
        row.source = snapshot.source
        row.retrieved_at = snapshot.retrieved_at
        row.period_start = snapshot.period_start
        row.period_end = snapshot.period_end
        row.point_count = snapshot.point_count
        row.hook_retention_ratio = snapshot.hook_retention_ratio
        row.opening_segment_retention_ratio = snapshot.opening_segment_retention_ratio
        row.format_spec = snapshot.format_spec.to_dict()
        row.timeline_events = [e.to_dict() for e in snapshot.timeline_events]
        row.mapped_points = [p.to_dict() for p in snapshot.mapped_points]
        row.hook_summary = snapshot.hook_summary.to_dict() if snapshot.hook_summary is not None else None
        row.opening_segment_summary = (
            snapshot.opening_segment_summary.to_dict() if snapshot.opening_segment_summary is not None else None
        )
        row.event_summaries = [s.to_dict() for s in snapshot.event_summaries]
        row.schema_version = snapshot.schema_version
        row.metric_definitions = dict(snapshot.metric_definitions)
        row.updated_at = now
        db.execute(
            delete(RetentionTimelinePointRow).where(
                RetentionTimelinePointRow.snapshot_id == row.id,
                RetentionTimelinePointRow.tenant_id == tenant_id,
            )
        )
        db.flush()

    point_rows: list[RetentionTimelinePointRow] = []
    for idx, pt in enumerate(snapshot.mapped_points):
        pr = RetentionTimelinePointRow(
            snapshot_id=row.id,
            tenant_id=tenant_id,
            point_index=idx,
            time_ms=pt.time_ms,
            time_s=pt.time_s,
            elapsed_ratio=pt.elapsed_ratio,
            audience_watch_ratio=pt.audience_watch_ratio,
            relative_retention_performance=pt.relative_retention_performance,
            timeline_event_id=pt.timeline_event_id,
            timeline_event_kind=pt.timeline_event_kind,
            in_hook_window=pt.in_hook_window,
            in_opening_segment=pt.in_opening_segment,
            retrieved_at=pt.retrieved_at,
            metric_definition=dict(pt.metric_definition),
        )
        db.add(pr)
        point_rows.append(pr)
    db.flush()

    return _row_to_snapshot_dict(row, point_rows)


def list_snapshots_db(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID | None = None,
    publication_id: uuid.UUID | None = None,
    format_key: str | None = None,
    retention_status: RetentionStatus | None = None,
    external_video_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List tenant-owned retention timeline snapshots."""
    if not 1 <= limit <= 500:
        raise RetentionTimelineValidationError("limit must be between 1 and 500")
    if retention_status is not None and retention_status not in ("available", "unavailable"):
        raise RetentionTimelineValidationError(
            f"retention_status must be 'available' or 'unavailable', got {retention_status!r}"
        )
    stmt = select(RetentionTimelineSnapshotRow).where(RetentionTimelineSnapshotRow.tenant_id == tenant_id)
    if job_id is not None:
        stmt = stmt.where(RetentionTimelineSnapshotRow.job_id == job_id)
    if publication_id is not None:
        stmt = stmt.where(RetentionTimelineSnapshotRow.publication_id == publication_id)
    if format_key is not None:
        stmt = stmt.where(RetentionTimelineSnapshotRow.format_key == normalize_format_key(format_key))
    if retention_status is not None:
        stmt = stmt.where(RetentionTimelineSnapshotRow.retention_status == retention_status)
    if external_video_id is not None:
        stmt = stmt.where(RetentionTimelineSnapshotRow.external_video_id == external_video_id.strip())
    stmt = stmt.order_by(
        RetentionTimelineSnapshotRow.retrieved_at.desc(),
        RetentionTimelineSnapshotRow.created_at.desc(),
    ).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_row_to_snapshot_dict(r) for r in rows]


def get_snapshot_db(db: Session, *, tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> dict[str, Any]:
    """Fetch one tenant-owned retention timeline snapshot with its normalized stored points (404 cross-tenant)."""
    row = db.execute(
        select(RetentionTimelineSnapshotRow).where(
            RetentionTimelineSnapshotRow.id == snapshot_id,
            RetentionTimelineSnapshotRow.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise RetentionTimelineNotFoundError(f"Retention timeline snapshot {snapshot_id} not found")
    point_rows = (
        db.execute(
            select(RetentionTimelinePointRow)
            .where(
                RetentionTimelinePointRow.snapshot_id == row.id,
                RetentionTimelinePointRow.tenant_id == tenant_id,
            )
            .order_by(RetentionTimelinePointRow.point_index.asc())
        )
        .scalars()
        .all()
    )
    return _row_to_snapshot_dict(row, point_rows)


def list_job_snapshots_db(db: Session, *, tenant_id: uuid.UUID, job_id: uuid.UUID) -> list[dict[str, Any]]:
    """List retention timeline snapshots linked to one tenant-owned job (404 cross-tenant)."""
    exists = db.execute(select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id)).scalar_one_or_none()
    if exists is None:
        raise RetentionTimelineNotFoundError(f"Job {job_id} not found")
    return list_snapshots_db(db, tenant_id=tenant_id, job_id=job_id, limit=500)


def delete_snapshot_db(db: Session, *, tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> None:
    """Delete one tenant-owned retention timeline snapshot and its points (404 cross-tenant)."""
    row = db.execute(
        select(RetentionTimelineSnapshotRow).where(
            RetentionTimelineSnapshotRow.id == snapshot_id,
            RetentionTimelineSnapshotRow.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise RetentionTimelineNotFoundError(f"Retention timeline snapshot {snapshot_id} not found")
    db.delete(row)
    db.flush()
