"""Anti-shadowban YouTube channel slow-ramp cadence scheduler and slot optimizer.

Pure Python 3.13 standard library (`zoneinfo`, `datetime`, `math`, `hmac`, `hashlib`,
`sqlite3`, `json`, `os`, `re`) + Pydantic v2 models with zero external numeric or ML
dependencies:

1. ``compute_daily_publish_cap``: enforces age-gated slow-ramp daily upload ceilings
   (``0..6d -> 1/day``, ``7..20d -> 2/day``, ``21..44d -> 3/day``, ``>=45d -> steady``)
   and automatically steps down (``1/day`` throttle on ``>=2`` low-impression uploads,
   ``0/day`` recovery pause on ``>=4``) to protect channel trust score.
2. ``plan_channel_publish_slots``: scores ``168`` weekly UTC hours across weighted IANA
   audience timezones, enforces ``min_spacing_hours`` between Shorts, applies a
   ``[-6h, +12h]`` Longform tentpole subscriber-push blackout, and injects deterministic
   HMAC-seeded organic timestamp jitter avoiding robotic ``:00/:15/:30/:45`` minutes and
   ``:00`` seconds.
3. ``check_topic_cooldown`` & ``order_queue_for_diversity``: hybrid word-Jaccard +
   character-trigram similarity over trailing ``lookback_days=14`` to defer near-duplicate
   topics (``similarity >= 0.55``), plus feasibility-lookahead queue reordering keeping
   consecutive same-pillar streaks ``<= max_consecutive_same_pillar``.
4. ``ChannelCadenceStore`` & ``CadenceScheduleReceipt``: SQLite WAL store with
   idempotent ``reserve_publish_schedule``, ``409`` overlap double-booking prevention,
   HMAC-SHA256 receipt verification (``422`` on tamper), ``404`` tenant isolation, and
   ``O_NOFOLLOW`` symlink guards.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import sys
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

__all__ = [
    "BookedChannelSlot",
    "CadenceScheduleReceipt",
    "ChannelCadenceConflictError",
    "ChannelCadenceError",
    "ChannelCadenceNotFoundError",
    "ChannelCadenceStore",
    "ChannelCadenceValidationError",
    "DailyPublishCapDecision",
    "DiversityQueueResult",
    "PlannedPublishSlot",
    "PublishedTopicRecord",
    "QueuedVideoCandidate",
    "SlotReservationItem",
    "TopicCooldownVerdict",
    "check_topic_cooldown",
    "compute_daily_publish_cap",
    "order_queue_for_diversity",
    "plan_channel_publish_slots",
    "verify_cadence_receipt",
]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_MIN_SIGNING_SECRET_BYTES = 16

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "your",
        "into",
        "how",
        "why",
        "what",
        "when",
        "where",
        "are",
        "was",
        "were",
        "will",
        "can",
        "you",
        "our",
        "out",
        "about",
    }
)

# Organic minutes inside [3..57] excluding robotic quarter-hour marks {0, 15, 30, 45}
_ORGANIC_MINUTES: tuple[int, ...] = tuple(m for m in range(3, 58) if m not in {0, 15, 30, 45})

# Normalized local-hour mobile/Shorts engagement curve (00:00 .. 23:00 local time)
_LOCAL_HOUR_ENGAGEMENT: tuple[float, ...] = (
    0.34,  # 00
    0.20,  # 01
    0.14,  # 02
    0.12,  # 03
    0.14,  # 04
    0.22,  # 05
    0.38,  # 06
    0.58,  # 07
    0.68,  # 08
    0.66,  # 09
    0.64,  # 10
    0.76,  # 11
    0.84,  # 12 (lunch peak)
    0.78,  # 13
    0.70,  # 14
    0.74,  # 15
    0.83,  # 16
    0.90,  # 17 (commute)
    0.96,  # 18
    1.00,  # 19 (evening prime)
    0.98,  # 20
    0.91,  # 21
    0.72,  # 22
    0.50,  # 23
)


class ChannelCadenceError(Exception):
    """Base error for channel warmup cadence and slot scheduling operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ChannelCadenceValidationError(ChannelCadenceError, ValueError):
    """Raised with HTTP 422 semantics on invalid timezones, parameters, or tampered receipts."""

    status_code: int = 422


class ChannelCadenceConflictError(ChannelCadenceError):
    """Raised with HTTP 409 semantics on overlapping slot reservations."""

    status_code: int = 409


class ChannelCadenceNotFoundError(ChannelCadenceError, LookupError):
    """Raised with HTTP 404 semantics on missing or cross-tenant schedule receipts."""

    status_code: int = 404


def _validate_safe_id(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise ChannelCadenceValidationError(f"Invalid {field_name}: {value!r}")
    return cleaned


def _validate_timezone(tz_name: str) -> ZoneInfo:
    cleaned = tz_name.strip()
    if not cleaned:
        raise ChannelCadenceValidationError("Timezone name must not be empty.")
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ChannelCadenceValidationError(f"Invalid IANA timezone {tz_name!r}: {exc}") from exc


def _require_utc_datetime(dt: datetime, field_name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ChannelCadenceValidationError(f"{field_name} must be timezone-aware.")
    return dt.astimezone(UTC)


def _validate_signing_secret(secret: str | bytes) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if len(raw) < _MIN_SIGNING_SECRET_BYTES:
        raise ChannelCadenceValidationError(f"signing_secret must be at least {_MIN_SIGNING_SECRET_BYTES} bytes.")
    return raw


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    """Allow standard Darwin root symlinks (/var -> private/var) for OS temp dirs."""
    if sys.platform != "darwin" or candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path, *, label: str) -> Path:
    raw_path = Path(path)
    if not str(raw_path).strip():
        raise ChannelCadenceValidationError(f"{label} must not be empty.")
    expanded = raw_path.expanduser()
    probe = expanded if expanded.is_absolute() else Path.cwd() / expanded
    parts = probe.parts
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink() and not _is_macos_private_root_symlink(cur):
            raise ChannelCadenceValidationError(f"Symlink path rejected for {label}: {cur}")
    return probe


class DailyPublishCapDecision(BaseModel):
    """Computed daily upload cap accounting for slow-ramp age tier and impression health."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    channel_age_days: int
    ramp_tier: Literal["seed_week_1", "warmup_weeks_2_3", "ramp_weeks_4_6", "steady_state"]
    base_daily_cap: int
    effective_daily_cap: int
    cooldown_active: bool
    zero_or_low_impression_streak: int
    primary_timezone: str
    rationale: str


class PlannedPublishSlot(BaseModel):
    """Optimized, organically jittered UTC publish slot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_index: int
    scheduled_at_utc: datetime
    audience_score: float
    dominant_timezone: str
    jitter_minute: int
    jitter_second: int


class PublishedTopicRecord(BaseModel):
    """Historical or already-scheduled video record used for topic cooldown checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    title: str
    topic_pillar: str
    published_at_utc: datetime
    summary_keywords: tuple[str, ...] = ()

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ChannelCadenceValidationError(str(exc)) from exc

    @field_validator("video_id", "topic_pillar")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid identifier: {value!r}")
        return value.strip()

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("title must be 1..200 non-empty characters.")
        return cleaned

    @field_validator("published_at_utc")
    @classmethod
    def _check_dt(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("published_at_utc must be timezone-aware.")
        return value.astimezone(UTC)


class QueuedVideoCandidate(BaseModel):
    """Candidate video awaiting topic cooldown filtering and pillar-diverse ordering."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    title: str
    topic_pillar: str
    priority_score: float = Field(default=1.0)
    summary_keywords: tuple[str, ...] = ()

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ChannelCadenceValidationError(str(exc)) from exc

    @field_validator("video_id", "topic_pillar")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid identifier: {value!r}")
        return value.strip()

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("title must be 1..200 non-empty characters.")
        return cleaned

    @field_validator("priority_score")
    @classmethod
    def _check_priority(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("priority_score must be finite.")
        return value


class TopicCooldownVerdict(BaseModel):
    """Topic-cannibalization cooldown check outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    on_cooldown: bool
    max_similarity: float
    matched_video_id: str | None
    recommended_action: Literal["ALLOW", "DEFER"]


class DiversityQueueResult(BaseModel):
    """Pillar-diversified candidate queue result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ordered_candidates: list[QueuedVideoCandidate]
    max_observed_consecutive_pillar: int
    pillar_streak_cap_satisfied: bool


class SlotReservationItem(BaseModel):
    """Video slot item to reserve atomically on a channel schedule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    topic_pillar: str
    scheduled_at_utc: datetime

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ChannelCadenceValidationError(str(exc)) from exc

    @field_validator("video_id", "topic_pillar")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid identifier: {value!r}")
        return value.strip()

    @field_validator("scheduled_at_utc")
    @classmethod
    def _check_dt(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_at_utc must be timezone-aware.")
        return value.astimezone(UTC)


class BookedChannelSlot(BaseModel):
    """Persisted channel publish slot record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    channel_id: str
    video_id: str
    topic_pillar: str
    scheduled_at_utc: str
    schedule_request_id: str


class CadenceScheduleReceipt(BaseModel):
    """HMAC-SHA256 signed receipt for an atomic channel schedule reservation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    channel_id: str
    schedule_request_id: str
    slot_count: int
    min_spacing_hours: float
    slots: list[BookedChannelSlot]
    created_at: str
    signature_hmac_sha256: str


def compute_daily_publish_cap(
    *,
    channel_age_days: int,
    recent_impression_counts: Sequence[int] = (),
    max_steady_daily_posts: int = 4,
    low_impression_floor: int = 50,
    throttle_streak_threshold: int = 2,
    pause_streak_threshold: int = 4,
    primary_timezone: str = "UTC",
) -> DailyPublishCapDecision:
    """Compute safe daily upload cap with slow-ramp tiers and flatline stepdown."""
    if isinstance(channel_age_days, bool) or channel_age_days < 0:
        raise ChannelCadenceValidationError("channel_age_days must be an integer >= 0.")
    if isinstance(max_steady_daily_posts, bool) or not (1 <= max_steady_daily_posts <= 12):
        raise ChannelCadenceValidationError("max_steady_daily_posts must be within [1, 12].")
    if isinstance(low_impression_floor, bool) or low_impression_floor < 1:
        raise ChannelCadenceValidationError("low_impression_floor must be >= 1.")
    if throttle_streak_threshold < 1 or pause_streak_threshold <= throttle_streak_threshold:
        raise ChannelCadenceValidationError("Require 1 <= throttle_streak_threshold < pause_streak_threshold.")
    _validate_timezone(primary_timezone)

    for imp in recent_impression_counts:
        if isinstance(imp, bool) or imp < 0:
            raise ChannelCadenceValidationError("recent_impression_counts must contain non-negative ints.")

    ramp_tier: Literal["seed_week_1", "warmup_weeks_2_3", "ramp_weeks_4_6", "steady_state"]
    if channel_age_days <= 6:
        ramp_tier = "seed_week_1"
        base_cap = 1
    elif channel_age_days <= 20:
        ramp_tier = "warmup_weeks_2_3"
        base_cap = min(2, max_steady_daily_posts)
    elif channel_age_days <= 44:
        ramp_tier = "ramp_weeks_4_6"
        base_cap = min(3, max_steady_daily_posts)
    else:
        ramp_tier = "steady_state"
        base_cap = max_steady_daily_posts

    low_streak = 0
    for imp in reversed(recent_impression_counts):
        if imp < low_impression_floor:
            low_streak += 1
        else:
            break

    if low_streak >= pause_streak_threshold:
        cooldown_active = True
        effective_cap = 0
        rationale = (
            f"Paused (0/day): {low_streak} consecutive uploads below {low_impression_floor} "
            f"impressions; cooling down channel trust score."
        )
    elif low_streak >= throttle_streak_threshold:
        cooldown_active = True
        effective_cap = min(base_cap, 1)
        rationale = (
            f"Throttled to {effective_cap}/day: {low_streak} consecutive uploads below "
            f"{low_impression_floor} impressions."
        )
    else:
        cooldown_active = False
        effective_cap = base_cap
        rationale = f"Healthy ramp ({ramp_tier}): {effective_cap}/day ceiling."

    return DailyPublishCapDecision(
        channel_age_days=channel_age_days,
        ramp_tier=ramp_tier,
        base_daily_cap=base_cap,
        effective_daily_cap=effective_cap,
        cooldown_active=cooldown_active,
        zero_or_low_impression_streak=low_streak,
        primary_timezone=primary_timezone.strip(),
        rationale=rationale,
    )


def _deterministic_organic_jitter(channel_id: str, hour_iso: str, jitter_seed: str) -> tuple[int, int]:
    digest = hmac.new(
        jitter_seed.encode("utf-8"),
        f"{channel_id}|{hour_iso}".encode(),
        hashlib.sha256,
    ).digest()
    m_idx = int.from_bytes(digest[0:4], "big") % len(_ORGANIC_MINUTES)
    sec = 1 + (int.from_bytes(digest[4:8], "big") % 59)
    return _ORGANIC_MINUTES[m_idx], sec


def plan_channel_publish_slots(
    *,
    channel_id: str,
    window_start_utc: datetime,
    audience_timezone_weights: dict[str, float],
    slot_count: int,
    daily_cap: int,
    horizon_days: int = 7,
    min_spacing_hours: float = 4.0,
    longform_publish_times_utc: Sequence[datetime] = (),
    longform_blackout_before_h: float = 6.0,
    longform_blackout_after_h: float = 12.0,
    existing_reserved_times_utc: Sequence[datetime] = (),
    jitter_seed: str = "organic-cadence-v1",
) -> list[PlannedPublishSlot]:
    """Select peak multi-timezone UTC publish slots with Longform blackouts and organic jitter."""
    clean_channel = _validate_safe_id(channel_id, "channel_id")
    start_utc = _require_utc_datetime(window_start_utc, "window_start_utc")
    if isinstance(slot_count, bool) or slot_count < 1 or slot_count > 200:
        raise ChannelCadenceValidationError("slot_count must be within [1, 200].")
    if isinstance(daily_cap, bool) or daily_cap < 0 or daily_cap > 12:
        raise ChannelCadenceValidationError("daily_cap must be within [0, 12].")
    if isinstance(horizon_days, bool) or not (1 <= horizon_days <= 30):
        raise ChannelCadenceValidationError("horizon_days must be within [1, 30].")
    for fname, fval in (
        ("min_spacing_hours", min_spacing_hours),
        ("longform_blackout_before_h", longform_blackout_before_h),
        ("longform_blackout_after_h", longform_blackout_after_h),
    ):
        if not math.isfinite(fval) or fval < 0.0:
            raise ChannelCadenceValidationError(f"{fname} must be finite and >= 0.0.")
    if min_spacing_hours < 0.5:
        raise ChannelCadenceValidationError("min_spacing_hours must be >= 0.5.")
    if not jitter_seed.strip():
        raise ChannelCadenceValidationError("jitter_seed must not be empty.")
    if not audience_timezone_weights:
        raise ChannelCadenceValidationError("audience_timezone_weights must not be empty.")

    parsed_tzs: list[tuple[str, ZoneInfo, float]] = []
    weight_sum = 0.0
    for tz_name, weight in audience_timezone_weights.items():
        zi = _validate_timezone(tz_name)
        if isinstance(weight, bool) or not math.isfinite(weight) or weight <= 0.0:
            raise ChannelCadenceValidationError(f"Timezone weight for {tz_name!r} must be finite and > 0.0.")
        parsed_tzs.append((tz_name.strip(), zi, float(weight)))
        weight_sum += float(weight)

    norm_tzs = [(name, zi, w / weight_sum) for name, zi, w in parsed_tzs]
    if daily_cap == 0:
        return []

    longform_utc = [_require_utc_datetime(dt, "longform_publish_times_utc") for dt in longform_publish_times_utc]
    reserved_utc = [_require_utc_datetime(dt, "existing_reserved_times_utc") for dt in existing_reserved_times_utc]

    before_delta = timedelta(hours=longform_blackout_before_h)
    after_delta = timedelta(hours=longform_blackout_after_h)
    min_spacing_s = min_spacing_hours * 3600.0

    aligned_hour = start_utc.replace(minute=0, second=0, microsecond=0)
    total_hours = horizon_days * 24

    candidates: list[tuple[float, datetime, str, int, int]] = []
    for h_offset in range(total_hours):
        hour_dt = aligned_hour + timedelta(hours=h_offset)
        j_min, j_sec = _deterministic_organic_jitter(
            clean_channel,
            hour_dt.isoformat(),
            jitter_seed,
        )
        cand_dt = hour_dt.replace(minute=j_min, second=j_sec, microsecond=0)
        if cand_dt < start_utc:
            continue

        # Longform tentpole subscriber-push blackout filter
        if any((lf - before_delta) <= cand_dt <= (lf + after_delta) for lf in longform_utc):
            continue

        score = 0.0
        dominant_tz = norm_tzs[0][0]
        dominant_contrib = -1.0
        for tz_name, zi, w in norm_tzs:
            local_dt = cand_dt.astimezone(zi)
            base_eng = _LOCAL_HOUR_ENGAGEMENT[local_dt.hour]
            weekend_bonus = 0.05 if local_dt.weekday() in (5, 6) else 0.0
            contrib = w * min(1.0, base_eng + weekend_bonus)
            score += contrib
            if contrib > dominant_contrib:
                dominant_contrib = contrib
                dominant_tz = tz_name

        candidates.append((round(score, 6), cand_dt, dominant_tz, j_min, j_sec))

    # Rank highest audience engagement score first, breaking ties chronologically
    candidates.sort(key=lambda item: (-item[0], item[1]))

    chosen: list[tuple[float, datetime, str, int, int]] = []
    day_counts: dict[str, int] = {}

    for score, cand_dt, dom_tz, j_min, j_sec in candidates:
        if len(chosen) >= slot_count:
            break
        day_key = cand_dt.strftime("%Y-%m-%d")
        if day_counts.get(day_key, 0) >= daily_cap:
            continue
        if any(abs((cand_dt - r_dt).total_seconds()) < min_spacing_s for r_dt in reserved_utc):
            continue
        if any(abs((cand_dt - prev[1]).total_seconds()) < min_spacing_s for prev in chosen):
            continue
        chosen.append((score, cand_dt, dom_tz, j_min, j_sec))
        day_counts[day_key] = day_counts.get(day_key, 0) + 1

    chosen.sort(key=lambda item: item[1])
    return [
        PlannedPublishSlot(
            slot_index=idx,
            scheduled_at_utc=item[1],
            audience_score=item[0],
            dominant_timezone=item[2],
            jitter_minute=item[3],
            jitter_second=item[4],
        )
        for idx, item in enumerate(chosen)
    ]


def _extract_tokens_and_trigrams(title: str, keywords: Sequence[str]) -> tuple[set[str], Counter[str]]:
    combined = f"{title} {' '.join(keywords)}".lower()
    words = {w for w in _WORD_RE.findall(combined) if w not in _STOPWORDS}
    compact = re.sub(r"[^a-z0-9]+", " ", combined).strip()
    padded = f"  {compact}  " if compact else ""
    trigrams: Counter[str] = Counter(padded[i : i + 3] for i in range(max(0, len(padded) - 2)))
    return words, trigrams


def _hybrid_topic_similarity(
    words_a: set[str],
    tri_a: Counter[str],
    words_b: set[str],
    tri_b: Counter[str],
) -> float:
    if not words_a and not words_b:
        word_jaccard = 0.0
    else:
        union_len = len(words_a | words_b)
        word_jaccard = len(words_a & words_b) / union_len if union_len > 0 else 0.0

    if not tri_a or not tri_b:
        tri_cosine = 0.0
    else:
        dot = sum(v * tri_b.get(k, 0) for k, v in tri_a.items())
        norm_a = math.sqrt(sum(v * v for v in tri_a.values()))
        norm_b = math.sqrt(sum(v * v for v in tri_b.values()))
        tri_cosine = dot / (norm_a * norm_b) if norm_a > 0.0 and norm_b > 0.0 else 0.0

    return round(0.60 * word_jaccard + 0.40 * tri_cosine, 6)


def check_topic_cooldown(
    candidate: QueuedVideoCandidate,
    recent_history: Sequence[PublishedTopicRecord],
    *,
    reference_time_utc: datetime,
    lookback_days: int = 14,
    similarity_threshold: float = 0.55,
) -> TopicCooldownVerdict:
    """Check whether a queued video cannibalizes a topic published within lookback_days."""
    ref_utc = _require_utc_datetime(reference_time_utc, "reference_time_utc")
    if isinstance(lookback_days, bool) or not (1 <= lookback_days <= 180):
        raise ChannelCadenceValidationError("lookback_days must be within [1, 180].")
    if not math.isfinite(similarity_threshold) or not (0.10 <= similarity_threshold <= 1.0):
        raise ChannelCadenceValidationError("similarity_threshold must be within [0.10, 1.0].")

    cutoff_lo = ref_utc - timedelta(days=lookback_days)
    cutoff_hi = ref_utc + timedelta(days=lookback_days)
    cand_words, cand_tri = _extract_tokens_and_trigrams(candidate.title, candidate.summary_keywords)

    max_sim = 0.0
    matched_id: str | None = None
    for item in recent_history:
        if not (cutoff_lo <= item.published_at_utc <= cutoff_hi):
            continue
        hist_words, hist_tri = _extract_tokens_and_trigrams(item.title, item.summary_keywords)
        sim = _hybrid_topic_similarity(cand_words, cand_tri, hist_words, hist_tri)
        if sim > max_sim:
            max_sim = sim
            matched_id = item.video_id

    on_cooldown = max_sim >= similarity_threshold
    return TopicCooldownVerdict(
        video_id=candidate.video_id,
        on_cooldown=on_cooldown,
        max_similarity=max_sim,
        matched_video_id=matched_id if on_cooldown else None,
        recommended_action="DEFER" if on_cooldown else "ALLOW",
    )


def _max_consecutive_run(pillars: Sequence[str]) -> int:
    best = 0
    cur = 0
    last: str | None = None
    for p in pillars:
        if p == last:
            cur += 1
        else:
            last = p
            cur = 1
        if cur > best:
            best = cur
    return best


def order_queue_for_diversity(
    candidates: Sequence[QueuedVideoCandidate],
    *,
    max_consecutive_same_pillar: int = 2,
    trailing_pillars: Sequence[str] = (),
) -> DiversityQueueResult:
    """Reorder queued candidates to prevent > max_consecutive_same_pillar consecutive repeats."""
    if isinstance(max_consecutive_same_pillar, bool) or max_consecutive_same_pillar < 1:
        raise ChannelCadenceValidationError("max_consecutive_same_pillar must be >= 1.")
    seen_ids: set[str] = set()
    for c in candidates:
        if c.video_id in seen_ids:
            raise ChannelCadenceValidationError(f"Duplicate candidate video_id: {c.video_id!r}")
        seen_ids.add(c.video_id)

    pool = sorted(candidates, key=lambda c: (-c.priority_score, c.video_id))
    history_pillars = [p.strip() for p in trailing_pillars if p.strip()]
    ordered: list[QueuedVideoCandidate] = []
    remaining_counts: Counter[str] = Counter(c.topic_pillar for c in pool)

    def _tail_streak(pillar: str) -> int:
        seq = history_pillars + [x.topic_pillar for x in ordered]
        run = 0
        for p in reversed(seq):
            if p == pillar:
                run += 1
            else:
                break
        return run

    while pool:
        total_after_pick = len(pool) - 1
        legal = [c for c in pool if _tail_streak(c.topic_pillar) < max_consecutive_same_pillar]

        if legal:
            feasible: list[QueuedVideoCandidate] = []
            for cand in legal:
                rem_after = remaining_counts.copy()
                rem_after[cand.topic_pillar] -= 1
                ok = True
                for p_cnt in rem_after.values():
                    if p_cnt <= 0:
                        continue
                    other_slots = total_after_pick - p_cnt
                    # If cand ends with p_name, first block has fewer slots left; conservative bound:
                    max_fit = (other_slots + 1) * max_consecutive_same_pillar
                    if p_cnt > max_fit:
                        ok = False
                        break
                if ok:
                    feasible.append(cand)

            pick = (
                feasible[0]
                if feasible
                else max(legal, key=lambda c: (remaining_counts[c.topic_pillar], c.priority_score))
            )
        else:
            pick = pool[0]

        ordered.append(pick)
        pool.remove(pick)
        remaining_counts[pick.topic_pillar] -= 1

    full_pillars = history_pillars + [c.topic_pillar for c in ordered]
    max_obs = _max_consecutive_run(full_pillars)
    return DiversityQueueResult(
        ordered_candidates=ordered,
        max_observed_consecutive_pillar=max_obs,
        pillar_streak_cap_satisfied=max_obs <= max_consecutive_same_pillar,
    )


def _canonical_receipt_bytes(data: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in data.items() if k != "signature_hmac_sha256"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_receipt_dict(data: dict[str, Any], secret_bytes: bytes) -> str:
    return hmac.new(secret_bytes, _canonical_receipt_bytes(data), hashlib.sha256).hexdigest()


def verify_cadence_receipt(
    receipt: CadenceScheduleReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify HMAC-SHA256 integrity of a CadenceScheduleReceipt; raises 422 on tamper."""
    secret_bytes = _validate_signing_secret(signing_secret)
    expected = _sign_receipt_dict(receipt.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(expected, receipt.signature_hmac_sha256):
        raise ChannelCadenceValidationError("CadenceScheduleReceipt HMAC verification failed.")
    return True


class ChannelCadenceStore:
    """SQLite WAL store for idempotent channel slot reservations and signed schedule receipts."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        self._db_path = _reject_symlink_chain(Path(db_path), label="db_path")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path.exists() and self._db_path.is_symlink():
            raise ChannelCadenceValidationError(f"Symlink db_path rejected: {self._db_path}")
        self._secret_bytes = _validate_signing_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"ChannelCadenceStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.exists() and self._db_path.is_symlink():
            raise ChannelCadenceValidationError(f"Symlink db_path rejected: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cadence_schedule_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    schedule_request_id TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    slot_count INTEGER NOT NULL,
                    min_spacing_hours REAL NOT NULL,
                    slots_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hmac_sha256 TEXT NOT NULL,
                    UNIQUE (tenant_id, channel_id, schedule_request_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_reserved_slots (
                    tenant_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    topic_pillar TEXT NOT NULL,
                    scheduled_epoch_s REAL NOT NULL,
                    scheduled_at_utc TEXT NOT NULL,
                    schedule_request_id TEXT NOT NULL,
                    receipt_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, channel_id, video_id),
                    FOREIGN KEY (receipt_id)
                        REFERENCES cadence_schedule_receipts (receipt_id)
                        ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_channel_reserved_slots_epoch
                ON channel_reserved_slots (tenant_id, channel_id, scheduled_epoch_s)
                """
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def inspect_pragmas(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}
        finally:
            conn.close()

    def _row_to_receipt(self, row: sqlite3.Row) -> CadenceScheduleReceipt:
        try:
            rec = CadenceScheduleReceipt(
                receipt_id=str(row["receipt_id"]),
                tenant_id=str(row["tenant_id"]),
                channel_id=str(row["channel_id"]),
                schedule_request_id=str(row["schedule_request_id"]),
                slot_count=int(row["slot_count"]),
                min_spacing_hours=float(row["min_spacing_hours"]),
                slots=[BookedChannelSlot(**s) for s in json.loads(str(row["slots_json"]))],
                created_at=str(row["created_at"]),
                signature_hmac_sha256=str(row["signature_hmac_sha256"]),
            )
        except (ValidationError, ValueError, TypeError) as exc:
            raise ChannelCadenceValidationError(f"Corrupted schedule receipt row: {exc}") from exc
        verify_cadence_receipt(rec, signing_secret=self._secret_bytes)
        return rec

    def reserve_publish_schedule(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        schedule_request_id: str,
        slots: Sequence[SlotReservationItem],
        min_spacing_hours: float = 4.0,
    ) -> CadenceScheduleReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_channel = _validate_safe_id(channel_id, "channel_id")
        clean_req = _validate_safe_id(schedule_request_id, "schedule_request_id")
        if not slots:
            raise ChannelCadenceValidationError("slots must not be empty.")
        if not math.isfinite(min_spacing_hours) or min_spacing_hours < 0.5:
            raise ChannelCadenceValidationError("min_spacing_hours must be finite and >= 0.5.")

        sorted_items = sorted(slots, key=lambda s: (s.scheduled_at_utc, s.video_id))
        seen_vids: set[str] = set()
        min_spacing_s = min_spacing_hours * 3600.0
        for idx, item in enumerate(sorted_items):
            if item.video_id in seen_vids:
                raise ChannelCadenceValidationError(f"Duplicate video_id in request: {item.video_id!r}")
            seen_vids.add(item.video_id)
            if idx > 0:
                delta_s = (item.scheduled_at_utc - sorted_items[idx - 1].scheduled_at_utc).total_seconds()
                if delta_s < min_spacing_s:
                    raise ChannelCadenceConflictError(
                        f"Intra-request slots violate min_spacing_hours={min_spacing_hours}."
                    )

        booked_models = [
            BookedChannelSlot(
                tenant_id=clean_tenant,
                channel_id=clean_channel,
                video_id=item.video_id,
                topic_pillar=item.topic_pillar,
                scheduled_at_utc=item.scheduled_at_utc.isoformat(),
                schedule_request_id=clean_req,
            )
            for item in sorted_items
        ]
        canonical_payload = json.dumps(
            {
                "min_spacing_hours": round(min_spacing_hours, 6),
                "slots": [b.model_dump(mode="json") for b in booked_models],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        payload_sha = hashlib.sha256(canonical_payload).hexdigest()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT * FROM cadence_schedule_receipts
                WHERE tenant_id = ? AND channel_id = ? AND schedule_request_id = ?
                """,
                (clean_tenant, clean_channel, clean_req),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                if str(existing["payload_sha256"]) != payload_sha:
                    raise ChannelCadenceValidationError(f"Conflicting payload for schedule_request_id {clean_req!r}.")
                return self._row_to_receipt(existing)

            existing_slots = conn.execute(
                """
                SELECT video_id, scheduled_epoch_s, scheduled_at_utc
                FROM channel_reserved_slots
                WHERE tenant_id = ? AND channel_id = ?
                """,
                (clean_tenant, clean_channel),
            ).fetchall()

            for item in sorted_items:
                cand_epoch = item.scheduled_at_utc.timestamp()
                for row in existing_slots:
                    if str(row["video_id"]) == item.video_id:
                        conn.execute("ROLLBACK")
                        raise ChannelCadenceConflictError(
                            f"video_id {item.video_id!r} is already scheduled on {clean_channel!r}."
                        )
                    if abs(cand_epoch - float(row["scheduled_epoch_s"])) < min_spacing_s:
                        conn.execute("ROLLBACK")
                        raise ChannelCadenceConflictError(
                            f"Slot {item.scheduled_at_utc.isoformat()} conflicts within "
                            f"{min_spacing_hours}h of booked slot {row['scheduled_at_utc']}."
                        )

            unsigned: dict[str, Any] = {
                "receipt_id": f"csr_{uuid.uuid4().hex}",
                "tenant_id": clean_tenant,
                "channel_id": clean_channel,
                "schedule_request_id": clean_req,
                "slot_count": len(booked_models),
                "min_spacing_hours": round(min_spacing_hours, 6),
                "slots": [b.model_dump(mode="json") for b in booked_models],
                "created_at": datetime.now(UTC).isoformat(),
            }
            sig = _sign_receipt_dict(unsigned, self._secret_bytes)
            receipt = CadenceScheduleReceipt(**unsigned, signature_hmac_sha256=sig)

            conn.execute(
                """
                INSERT INTO cadence_schedule_receipts (
                    receipt_id, tenant_id, channel_id, schedule_request_id,
                    payload_sha256, slot_count, min_spacing_hours, slots_json,
                    created_at, signature_hmac_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.tenant_id,
                    receipt.channel_id,
                    receipt.schedule_request_id,
                    payload_sha,
                    receipt.slot_count,
                    receipt.min_spacing_hours,
                    json.dumps([b.model_dump(mode="json") for b in booked_models], separators=(",", ":")),
                    receipt.created_at,
                    receipt.signature_hmac_sha256,
                ),
            )
            for item, booked in zip(sorted_items, booked_models, strict=True):
                conn.execute(
                    """
                    INSERT INTO channel_reserved_slots (
                        tenant_id, channel_id, video_id, topic_pillar,
                        scheduled_epoch_s, scheduled_at_utc, schedule_request_id, receipt_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_tenant,
                        clean_channel,
                        booked.video_id,
                        booked.topic_pillar,
                        item.scheduled_at_utc.timestamp(),
                        booked.scheduled_at_utc,
                        clean_req,
                        receipt.receipt_id,
                    ),
                )
            conn.execute("COMMIT")
            return receipt
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_schedule_receipt(self, tenant_id: str, receipt_id: str) -> CadenceScheduleReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_id = _validate_safe_id(receipt_id, "receipt_id")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM cadence_schedule_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (clean_id, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ChannelCadenceNotFoundError(
                f"CadenceScheduleReceipt {clean_id!r} not found for tenant {clean_tenant!r}."
            )
        return self._row_to_receipt(row)

    def list_channel_slots(self, tenant_id: str, channel_id: str) -> list[BookedChannelSlot]:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_channel = _validate_safe_id(channel_id, "channel_id")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT tenant_id, channel_id, video_id, topic_pillar,
                       scheduled_at_utc, schedule_request_id
                FROM channel_reserved_slots
                WHERE tenant_id = ? AND channel_id = ?
                ORDER BY scheduled_epoch_s ASC
                """,
                (clean_tenant, clean_channel),
            ).fetchall()
        finally:
            conn.close()
        return [
            BookedChannelSlot(
                tenant_id=str(r["tenant_id"]),
                channel_id=str(r["channel_id"]),
                video_id=str(r["video_id"]),
                topic_pillar=str(r["topic_pillar"]),
                scheduled_at_utc=str(r["scheduled_at_utc"]),
                schedule_request_id=str(r["schedule_request_id"]),
            )
            for r in rows
        ]
