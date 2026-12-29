"""YouTube longform mid-roll ad placer, sponsor slot optimizer, exclusivity guard, and FTC enforcer.

Implements Lane A96 deliverables using Python 3.13 stdlib and Pydantic only:
1. ``plan_midroll_ad_breaks``: YouTube Partner Program ``>= 480.0s`` (8:00) eligibility gate,
   natural breath/sentence/scene/chapter cut scoring (never cutting mid-word or mid-sentence),
   hook/outro/sponsor exclusion blackouts, and exact weighted interval dynamic programming.
2. ``select_sponsor_integration_slot``: ``pre_mid`` (20%..40%) and ``mid_late`` (55%..75%)
   baked-in sponsor read slot selection via topical transition smoothness + retention stability.
3. ``audit_sponsor_deal_compliance``: Category/competitor exclusivity window enforcement (``409``)
   across channel upload ledgers + script/description text, plus YouTube ``paidProductPlacement``
   and ``<= 5.0s`` FTC paid-promotion disclosure enforcement (``422``).
4. ``SponsorMidrollStore`` & ``MonetizationSlotReceipt``: SQLite WAL persistence with ``BEGIN IMMEDIATE``,
   idempotent replay, cross-tenant ``404`` isolation, ``O_NOFOLLOW``/symlink ``422`` guards, and
   HMAC-SHA256 tamper verification.
"""

from __future__ import annotations

import bisect
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

_REDACTED_MARKER = "[REDACTED]"
_WORD_RE = re.compile(r"[a-z0-9]+")

_FTC_EXPLICIT_PHRASES: tuple[str, ...] = (
    "sponsored by",
    "partnered with",
    "paid partnership",
    "paid promotion",
    "brought to you by",
    "advertisement",
)
_FTC_HASHTAG_RE = re.compile(r"(?:^|\s)#(?:ad|sponsored)\b", re.IGNORECASE)

_SQL_CREATE_COMMITMENTS = """
CREATE TABLE IF NOT EXISTS sponsor_commitments (
    slot_plan_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    deal_id TEXT NOT NULL,
    brand_name TEXT NOT NULL,
    brand_domain TEXT NOT NULL,
    category_slug TEXT NOT NULL,
    publish_date TEXT NOT NULL,
    exclusivity_window_days INTEGER NOT NULL,
    sponsor_insert_at_s REAL NOT NULL,
    sponsor_resume_at_s REAL NOT NULL,
    total_expected_ad_rpm_usd REAL NOT NULL,
    compliance_verdict TEXT NOT NULL,
    deal_json TEXT NOT NULL,
    sponsor_slot_json TEXT NOT NULL,
    midroll_plan_json TEXT NOT NULL,
    compliance_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    hmac_sha256 TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    UNIQUE(tenant_id, idempotency_key)
)
"""

_SQL_CREATE_MIDROLL_CUES = """
CREATE TABLE IF NOT EXISTS midroll_cue_sheets (
    slot_plan_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    break_index INTEGER NOT NULL,
    timestamp_s REAL NOT NULL,
    naturalness_score REAL NOT NULL,
    retention_survival_s_t REAL NOT NULL,
    expected_break_rpm_usd REAL NOT NULL,
    matched_signals_json TEXT NOT NULL,
    silence_duration_s REAL NOT NULL,
    PRIMARY KEY (slot_plan_id, break_index),
    FOREIGN KEY (slot_plan_id) REFERENCES sponsor_commitments(slot_plan_id) ON DELETE CASCADE
)
"""

_SQL_CREATE_CHANNEL_IDX = """
CREATE INDEX IF NOT EXISTS idx_sponsor_commitments_channel_date
ON sponsor_commitments (tenant_id, channel_id, publish_date)
"""

_SQL_SELECT_BY_IDEM = """
SELECT slot_plan_id, request_sha256
FROM sponsor_commitments
WHERE tenant_id = ? AND idempotency_key = ?
"""

_SQL_SELECT_EXISTING_PLAN_ID = """
SELECT tenant_id, idempotency_key
FROM sponsor_commitments
WHERE slot_plan_id = ?
"""

_SQL_SELECT_CHANNEL_LEDGER = """
SELECT video_id, channel_id, publish_date, brand_name, brand_domain, category_slug
FROM sponsor_commitments
WHERE tenant_id = ? AND channel_id = ?
ORDER BY publish_date ASC, slot_plan_id ASC
"""

_SQL_INSERT_COMMITMENT = """
INSERT INTO sponsor_commitments (
    slot_plan_id,
    tenant_id,
    channel_id,
    video_id,
    idempotency_key,
    request_sha256,
    deal_id,
    brand_name,
    brand_domain,
    category_slug,
    publish_date,
    exclusivity_window_days,
    sponsor_insert_at_s,
    sponsor_resume_at_s,
    total_expected_ad_rpm_usd,
    compliance_verdict,
    deal_json,
    sponsor_slot_json,
    midroll_plan_json,
    compliance_json,
    payload_sha256,
    hmac_sha256,
    created_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_INSERT_CUE = """
INSERT INTO midroll_cue_sheets (
    slot_plan_id,
    tenant_id,
    break_index,
    timestamp_s,
    naturalness_score,
    retention_survival_s_t,
    expected_break_rpm_usd,
    matched_signals_json,
    silence_duration_s
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_SELECT_PLAN = """
SELECT
    slot_plan_id,
    tenant_id,
    channel_id,
    video_id,
    idempotency_key,
    deal_id,
    category_slug,
    publish_date,
    exclusivity_window_days,
    sponsor_insert_at_s,
    sponsor_resume_at_s,
    total_expected_ad_rpm_usd,
    compliance_verdict,
    deal_json,
    sponsor_slot_json,
    midroll_plan_json,
    compliance_json,
    payload_sha256,
    hmac_sha256,
    created_at_utc
FROM sponsor_commitments
WHERE tenant_id = ? AND slot_plan_id = ?
"""

_SQL_SELECT_CUES_FOR_PLAN = """
SELECT timestamp_s
FROM midroll_cue_sheets
WHERE tenant_id = ? AND slot_plan_id = ?
ORDER BY break_index ASC
"""


class SponsorMidrollError(Exception):
    """Base error for sponsor read placement and mid-roll ad scheduling."""

    status_code: int = 400
    code: str = "sponsor_midroll_error"

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class SponsorMidrollValidationError(SponsorMidrollError):
    """Raised on eligibility, spacing, FTC compliance, receipt tamper, or path safety violations (422)."""

    status_code: int = 422
    code: str = "sponsor_midroll_validation_error"

    def __init__(self, message: str, *, report: SponsorComplianceAuditReport | None = None) -> None:
        super().__init__(message, status_code=422, code="sponsor_midroll_validation_error")
        self.report = report


class SponsorExclusivityConflictError(SponsorMidrollError):
    """Raised when a brand deal violates category or competitor exclusivity (409)."""

    status_code: int = 409
    code: str = "sponsor_exclusivity_conflict"

    def __init__(self, message: str, *, report: SponsorComplianceAuditReport | None = None) -> None:
        super().__init__(message, status_code=409, code="sponsor_exclusivity_conflict")
        self.report = report


class SponsorSlotConflictError(SponsorMidrollError):
    """Raised on non-matching idempotency replay or duplicate slot plan conflict (409)."""

    status_code: int = 409
    code: str = "sponsor_slot_conflict"


class SponsorSlotNotFoundError(SponsorMidrollError):
    """Raised when a monetization plan does not exist for the requesting tenant (404)."""

    status_code: int = 404
    code: str = "sponsor_slot_not_found"


class SilenceGap(BaseModel):
    """Detected acoustic breath or silence pause in the dialogue stem."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start_s: float
    end_s: float
    rms_dbfs: float = -48.0

    @model_validator(mode="after")
    def _validate_gap(self) -> SilenceGap:
        if not math.isfinite(self.start_s) or not math.isfinite(self.end_s) or self.start_s < 0.0:
            raise SponsorMidrollValidationError("SilenceGap timestamps must be finite and >= 0.0.")
        if self.end_s <= self.start_s:
            raise SponsorMidrollValidationError("SilenceGap end_s must be strictly greater than start_s.")
        if not math.isfinite(self.rms_dbfs) or self.rms_dbfs > -20.0:
            raise SponsorMidrollValidationError("SilenceGap rms_dbfs must be <= -20.0 dBFS.")
        return self

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


class SentenceBoundary(BaseModel):
    """Transcript terminal sentence boundary ensuring ads never split an utterance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float
    preceding_text: str
    terminal_punctuation: Literal[".", "!", "?"] = "."
    pause_after_s: float = 0.35

    @model_validator(mode="after")
    def _validate_boundary(self) -> SentenceBoundary:
        if not math.isfinite(self.timestamp_s) or self.timestamp_s < 0.0:
            raise SponsorMidrollValidationError("SentenceBoundary timestamp_s must be finite and >= 0.0.")
        if not self.preceding_text.strip():
            raise SponsorMidrollValidationError("SentenceBoundary preceding_text must not be empty.")
        if not math.isfinite(self.pause_after_s) or self.pause_after_s < 0.0:
            raise SponsorMidrollValidationError("SentenceBoundary pause_after_s must be >= 0.0.")
        return self


class SceneTransitionCue(BaseModel):
    """Editorial scene boundary cue along the timeline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float
    from_scene_id: str
    to_scene_id: str
    visual_cut_strength: float = 0.80

    @model_validator(mode="after")
    def _validate_transition(self) -> SceneTransitionCue:
        if not math.isfinite(self.timestamp_s) or self.timestamp_s < 0.0:
            raise SponsorMidrollValidationError("SceneTransitionCue timestamp_s must be finite and >= 0.0.")
        if not self.from_scene_id.strip() or not self.to_scene_id.strip():
            raise SponsorMidrollValidationError("SceneTransitionCue scene identifiers must be non-empty.")
        if not math.isfinite(self.visual_cut_strength) or not (0.0 <= self.visual_cut_strength <= 1.0):
            raise SponsorMidrollValidationError("SceneTransitionCue visual_cut_strength must be in [0.0, 1.0].")
        return self


class ChapterStartCue(BaseModel):
    """YouTube chapter start marker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float
    chapter_id: str
    title: str

    @model_validator(mode="after")
    def _validate_chapter(self) -> ChapterStartCue:
        if not math.isfinite(self.timestamp_s) or self.timestamp_s < 0.0:
            raise SponsorMidrollValidationError("ChapterStartCue timestamp_s must be finite and >= 0.0.")
        if not self.chapter_id.strip() or not self.title.strip():
            raise SponsorMidrollValidationError("ChapterStartCue chapter_id and title must be non-empty.")
        return self


class RetentionCurvePoint(BaseModel):
    """Audience survival curve sample S(t) in [0.0, 1.0]."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float
    survival_rate: float

    @model_validator(mode="after")
    def _validate_point(self) -> RetentionCurvePoint:
        if not math.isfinite(self.timestamp_s) or self.timestamp_s < 0.0:
            raise SponsorMidrollValidationError("RetentionCurvePoint timestamp_s must be finite and >= 0.0.")
        if not math.isfinite(self.survival_rate) or not (0.0 <= self.survival_rate <= 1.0):
            raise SponsorMidrollValidationError("RetentionCurvePoint survival_rate must be in [0.0, 1.0].")
        return self


class SponsorExclusionSpan(BaseModel):
    """Timeline span occupied by a baked-in sponsor integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start_s: float
    end_s: float
    label: str = "sponsor_read"

    @model_validator(mode="after")
    def _validate_span(self) -> SponsorExclusionSpan:
        if not math.isfinite(self.start_s) or not math.isfinite(self.end_s) or self.start_s < 0.0:
            raise SponsorMidrollValidationError("SponsorExclusionSpan bounds must be finite and >= 0.0.")
        if self.end_s <= self.start_s:
            raise SponsorMidrollValidationError("SponsorExclusionSpan end_s must exceed start_s.")
        return self


class CandidateCutObservation(BaseModel):
    """Explicit candidate cut observation annotated with speech boundary flags."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float
    in_mid_word: bool = False
    in_mid_sentence: bool = False
    label: str = ""

    @model_validator(mode="after")
    def _validate_obs(self) -> CandidateCutObservation:
        if not math.isfinite(self.timestamp_s) or self.timestamp_s < 0.0:
            raise SponsorMidrollValidationError("CandidateCutObservation timestamp_s must be finite and >= 0.0.")
        return self


class MidrollPolicyConfig(BaseModel):
    """Policy parameters governing YouTube mid-roll ad placement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_eligible_duration_s: float = 480.0
    require_midroll_eligible: bool = False
    min_gap_between_breaks_s: float = 120.0
    hook_blackout_start_s: float = 45.0
    outro_blackout_tail_s: float = 30.0
    sponsor_read_exclusion_buffer_s: float = 60.0
    base_ad_cpm_usd: float = 14.0
    fill_rate: float = 0.85
    naturalness_quality_floor: float = 0.25
    max_breaks: int | None = None

    @model_validator(mode="after")
    def _validate_policy(self) -> MidrollPolicyConfig:
        if not math.isfinite(self.min_eligible_duration_s) or self.min_eligible_duration_s < 480.0:
            raise SponsorMidrollValidationError("YouTube mid-roll min_eligible_duration_s must be >= 480.0s (8:00).")
        if not math.isfinite(self.min_gap_between_breaks_s) or self.min_gap_between_breaks_s < 120.0:
            raise SponsorMidrollValidationError("min_gap_between_breaks_s must be >= 120.0s.")
        if not math.isfinite(self.hook_blackout_start_s) or self.hook_blackout_start_s < 45.0:
            raise SponsorMidrollValidationError("hook_blackout_start_s must be >= 45.0s.")
        if not math.isfinite(self.outro_blackout_tail_s) or self.outro_blackout_tail_s < 30.0:
            raise SponsorMidrollValidationError("outro_blackout_tail_s must be >= 30.0s.")
        if not math.isfinite(self.sponsor_read_exclusion_buffer_s) or self.sponsor_read_exclusion_buffer_s < 60.0:
            raise SponsorMidrollValidationError("sponsor_read_exclusion_buffer_s must be >= 60.0s.")
        if not math.isfinite(self.base_ad_cpm_usd) or self.base_ad_cpm_usd <= 0.0:
            raise SponsorMidrollValidationError("base_ad_cpm_usd must be > 0.0.")
        if not math.isfinite(self.fill_rate) or not (0.0 < self.fill_rate <= 1.0):
            raise SponsorMidrollValidationError("fill_rate must be in (0.0, 1.0].")
        if not math.isfinite(self.naturalness_quality_floor) or not (0.0 <= self.naturalness_quality_floor <= 1.0):
            raise SponsorMidrollValidationError("naturalness_quality_floor must be in [0.0, 1.0].")
        if self.max_breaks is not None and self.max_breaks < 1:
            raise SponsorMidrollValidationError("max_breaks must be >= 1 when specified.")
        return self


class PlannedMidrollBreak(BaseModel):
    """Single optimal mid-roll ad break selected by dynamic programming."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    break_index: int
    timestamp_s: float
    naturalness_score: float
    retention_survival_s_t: float
    expected_break_rpm_usd: float
    matched_signals: tuple[str, ...]
    silence_duration_s: float


class MidrollBreakPlan(BaseModel):
    """Complete mid-roll break schedule and expected RPM diagnostic summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    video_duration_s: float
    midroll_eligible: bool
    breaks: tuple[PlannedMidrollBreak, ...]
    total_expected_ad_rpm_usd: float
    evaluated_candidate_count: int
    rejected_mid_utterance_count: int
    excluded_blackout_count: int
    solver_algorithm: Literal["exact_weighted_interval_dp"] = "exact_weighted_interval_dp"


class TimelineSceneSegment(BaseModel):
    """Editorial scene segment candidate for preceding a baked-in sponsor integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str
    start_s: float
    end_s: float
    chapter_title: str = ""
    transcript_text: str
    topic_keywords: tuple[str, ...] = ()
    retention_stability: float = 0.80
    ends_on_sentence_boundary: bool = True

    @model_validator(mode="after")
    def _validate_scene(self) -> TimelineSceneSegment:
        if not self.scene_id.strip():
            raise SponsorMidrollValidationError("TimelineSceneSegment scene_id must not be empty.")
        if not math.isfinite(self.start_s) or not math.isfinite(self.end_s) or self.start_s < 0.0:
            raise SponsorMidrollValidationError("TimelineSceneSegment timestamps must be finite and >= 0.0.")
        if self.end_s <= self.start_s:
            raise SponsorMidrollValidationError("TimelineSceneSegment end_s must exceed start_s.")
        if not math.isfinite(self.retention_stability) or not (0.0 <= self.retention_stability <= 1.0):
            raise SponsorMidrollValidationError("TimelineSceneSegment retention_stability must be in [0.0, 1.0].")
        return self


class SponsorReadBrief(BaseModel):
    """Specification of a 30s..90s baked-in sponsor read segment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sponsor_id: str
    brand_name: str
    product_name: str
    sponsor_duration_s: float
    value_prop_keywords: tuple[str, ...]
    preferred_zone: Literal["auto", "pre_mid", "mid_late"] = "auto"
    chapter_label_override: str | None = None

    @model_validator(mode="after")
    def _validate_brief(self) -> SponsorReadBrief:
        if not self.sponsor_id.strip() or not self.brand_name.strip() or not self.product_name.strip():
            raise SponsorMidrollValidationError("SponsorReadBrief identifiers and names must be non-empty.")
        if not math.isfinite(self.sponsor_duration_s) or not (30.0 <= self.sponsor_duration_s <= 90.0):
            raise SponsorMidrollValidationError(
                "Baked-in sponsor_duration_s must be between 30.0s and 90.0s inclusive."
            )
        cleaned_kw = [kw.strip().lower() for kw in self.value_prop_keywords if kw.strip()]
        if not cleaned_kw:
            raise SponsorMidrollValidationError("SponsorReadBrief value_prop_keywords must contain >= 1 keyword.")
        return self


class SponsorIntegrationSlot(BaseModel):
    """Optimal narrative slot selected for a baked-in sponsor integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    sponsor_id: str
    brand_name: str
    selected_zone: Literal["pre_mid", "mid_late"]
    preceding_scene_id: str
    following_scene_id: str | None
    insert_at_s: float
    resume_story_at_s: float
    sponsor_duration_s: float
    total_duration_with_sponsor_s: float
    sponsor_share: float
    topical_transition_score: float
    retention_stability_score: float
    composite_slot_score: float
    matched_bridge_keywords: tuple[str, ...]
    chapter_label: str
    skip_ahead_guard_hook: str


class SponsorDealContract(BaseModel):
    """Brand deal contract governing category and competitor exclusivity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    deal_id: str
    channel_id: str
    brand_name: str
    brand_domain: str
    category_slug: str
    competitor_brand_names: tuple[str, ...] = ()
    competitor_brand_domains: tuple[str, ...] = ()
    exclusivity_window_days: int = 14
    target_publish_date: date

    @model_validator(mode="after")
    def _validate_deal(self) -> SponsorDealContract:
        if (
            not self.deal_id.strip()
            or not self.channel_id.strip()
            or not self.brand_name.strip()
            or not self.brand_domain.strip()
            or not self.category_slug.strip()
        ):
            raise SponsorMidrollValidationError("SponsorDealContract required identifiers must be non-empty.")
        if self.exclusivity_window_days < 0 or self.exclusivity_window_days > 365:
            raise SponsorMidrollValidationError("exclusivity_window_days must be in [0, 365].")
        return self


class ChannelLedgerEntry(BaseModel):
    """Scheduled or published sponsor commitment on a channel ledger."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    channel_id: str
    publish_date: date
    status: Literal["scheduled", "published", "draft"] = "scheduled"
    sponsor_brand_name: str
    sponsor_brand_domain: str
    category_slug: str


class PaidPromotionDisclosureSpec(BaseModel):
    """YouTube API paidProductPlacement flag and FTC on-screen/spoken disclosure cues."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    youtube_paid_product_placement_flag: bool = Field(
        validation_alias=AliasChoices("youtube_paid_product_placement_flag", "paidProductPlacement")
    )
    onscreen_paid_promotion_overlay: bool
    onscreen_overlay_text: str = "Includes paid promotion"
    onscreen_overlay_offset_s: float = 0.0
    spoken_disclosure_text: str
    spoken_disclosure_offset_s: float
    description_disclosure_line: str = ""

    @model_validator(mode="after")
    def _validate_offsets(self) -> PaidPromotionDisclosureSpec:
        if not math.isfinite(self.onscreen_overlay_offset_s) or self.onscreen_overlay_offset_s < 0.0:
            raise SponsorMidrollValidationError("onscreen_overlay_offset_s must be finite and >= 0.0.")
        if not math.isfinite(self.spoken_disclosure_offset_s) or self.spoken_disclosure_offset_s < 0.0:
            raise SponsorMidrollValidationError("spoken_disclosure_offset_s must be finite and >= 0.0.")
        return self


class ExclusivityViolation(BaseModel):
    """Detailed brand exclusivity violation item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "category_window_conflict",
        "competitor_ledger_conflict",
        "competitor_script_mention",
        "competitor_description_mention",
    ]
    conflicting_video_id: str | None = None
    conflicting_brand: str
    days_apart: int | None = None
    detail: str


class FtcComplianceIssue(BaseModel):
    """Detailed FTC or YouTube paid-promotion compliance failure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    detail: str


class SponsorComplianceAuditReport(BaseModel):
    """Combined exclusivity + FTC disclosure compliance report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    deal_id: str
    video_id: str
    verdict: Literal["PASS", "BLOCK"]
    exclusivity_ok: bool
    ftc_disclosure_ok: bool
    exclusivity_violations: tuple[ExclusivityViolation, ...]
    ftc_issues: tuple[FtcComplianceIssue, ...]


class MonetizationSlotReceipt(BaseModel):
    """Tamper-evident HMAC-SHA256 receipt over a committed monetization plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_plan_id: str
    tenant_id: str
    channel_id: str
    video_id: str
    deal_id: str
    category_slug: str
    publish_date: str
    exclusivity_window_days: int
    sponsor_insert_at_s: float
    sponsor_resume_at_s: float
    midroll_timestamps_s: tuple[float, ...]
    total_expected_ad_rpm_usd: float
    compliance_verdict: Literal["PASS"]
    payload_sha256: str
    hmac_sha256: str
    created_at_utc: str


class PersistedMonetizationPlan(BaseModel):
    """Hydrated monetization plan and verified HMAC receipt from SQLite WAL storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_plan_id: str
    tenant_id: str
    channel_id: str
    video_id: str
    idempotency_key: str
    deal: SponsorDealContract
    sponsor_slot: SponsorIntegrationSlot
    midroll_plan: MidrollBreakPlan
    compliance_report: SponsorComplianceAuditReport
    receipt: MonetizationSlotReceipt


def _interpolate_retention(timestamp_s: float, video_duration_s: float, points: Sequence[RetentionCurvePoint]) -> float:
    if not points:
        frac = min(1.0, max(0.0, timestamp_s / max(video_duration_s, 1.0)))
        return max(0.15, min(1.0, 0.85 * math.exp(-0.55 * frac)))

    ordered = sorted(points, key=lambda item: item.timestamp_s)
    if timestamp_s <= ordered[0].timestamp_s:
        return ordered[0].survival_rate
    if timestamp_s >= ordered[-1].timestamp_s:
        return ordered[-1].survival_rate

    xs = [pt.timestamp_s for pt in ordered]
    idx = bisect.bisect_right(xs, timestamp_s) - 1
    left = ordered[idx]
    right = ordered[idx + 1]
    span = right.timestamp_s - left.timestamp_s
    if span <= 1e-9:
        return right.survival_rate
    alpha = (timestamp_s - left.timestamp_s) / span
    return max(0.0, min(1.0, left.survival_rate + alpha * (right.survival_rate - left.survival_rate)))


def _is_in_blackout(
    timestamp_s: float,
    video_duration_s: float,
    cfg: MidrollPolicyConfig,
    baked_sponsor_reads: Sequence[SponsorExclusionSpan],
) -> bool:
    if timestamp_s < cfg.hook_blackout_start_s - 1e-9:
        return True
    if timestamp_s > (video_duration_s - cfg.outro_blackout_tail_s) + 1e-9:
        return True
    buf = cfg.sponsor_read_exclusion_buffer_s
    for span in baked_sponsor_reads:
        if (span.start_s - buf) <= timestamp_s <= (span.end_s + buf):
            return True
    return False


def plan_midroll_ad_breaks(
    *,
    video_id: str,
    video_duration_s: float,
    silence_gaps: Sequence[SilenceGap] = (),
    sentence_boundaries: Sequence[SentenceBoundary] = (),
    scene_transitions: Sequence[SceneTransitionCue] = (),
    chapter_starts: Sequence[ChapterStartCue] = (),
    retention_curve: Sequence[RetentionCurvePoint] = (),
    baked_sponsor_reads: Sequence[SponsorExclusionSpan] = (),
    explicit_candidates: Sequence[CandidateCutObservation] = (),
    policy: MidrollPolicyConfig | None = None,
) -> MidrollBreakPlan:
    """Plan optimal natural-pause mid-roll ad breaks via exact weighted interval dynamic programming."""
    if not video_id.strip():
        raise SponsorMidrollValidationError("video_id must not be empty.")
    if not math.isfinite(video_duration_s) or video_duration_s <= 0.0:
        raise SponsorMidrollValidationError("video_duration_s must be finite and > 0.0.")

    cfg = policy or MidrollPolicyConfig()

    if video_duration_s < cfg.min_eligible_duration_s:
        if cfg.require_midroll_eligible:
            raise SponsorMidrollValidationError(
                f"Video duration {video_duration_s:.2f}s is below the YouTube {cfg.min_eligible_duration_s:.1f}s "
                "mid-roll eligibility threshold."
            )
        return MidrollBreakPlan(
            video_id=video_id,
            video_duration_s=round(video_duration_s, 3),
            midroll_eligible=False,
            breaks=(),
            total_expected_ad_rpm_usd=0.0,
            evaluated_candidate_count=0,
            rejected_mid_utterance_count=0,
            excluded_blackout_count=0,
        )

    rejected_mid_utterance = 0
    unsafe_speech_timestamps: list[float] = []
    safe_explicit_timestamps: list[float] = []
    for obs in explicit_candidates:
        if obs.in_mid_word or obs.in_mid_sentence:
            rejected_mid_utterance += 1
            unsafe_speech_timestamps.append(obs.timestamp_s)
        else:
            safe_explicit_timestamps.append(obs.timestamp_s)

    has_speech_timeline = bool(sentence_boundaries or silence_gaps)

    raw_anchors: list[float] = []
    for sb in sentence_boundaries:
        if sb.timestamp_s <= video_duration_s:
            raw_anchors.append(sb.timestamp_s)
    for gap in silence_gaps:
        midpoint = round(0.5 * (gap.start_s + gap.end_s), 3)
        if midpoint <= video_duration_s and not any(
            abs(midpoint - sb.timestamp_s) <= 0.55 for sb in sentence_boundaries
        ):
            raw_anchors.append(midpoint)
    for tr in scene_transitions:
        if tr.timestamp_s <= video_duration_s and not any(abs(tr.timestamp_s - t) <= 0.55 for t in raw_anchors):
            raw_anchors.append(tr.timestamp_s)
    for ch in chapter_starts:
        if ch.timestamp_s <= video_duration_s and not any(abs(ch.timestamp_s - t) <= 0.55 for t in raw_anchors):
            raw_anchors.append(ch.timestamp_s)
    for ts in safe_explicit_timestamps:
        if ts <= video_duration_s and not any(abs(ts - t) <= 0.55 for t in raw_anchors):
            raw_anchors.append(ts)

    raw_anchors.sort()

    excluded_blackout = 0
    scored_candidates: list[PlannedMidrollBreak] = []

    for ts in raw_anchors:
        if any(abs(ts - bad_ts) <= 0.35 for bad_ts in unsafe_speech_timestamps):
            # Already counted if exact explicit observation; count extra only if a separate cue collided.
            if not any(
                abs(ts - obs.timestamp_s) <= 1e-6
                for obs in explicit_candidates
                if obs.in_mid_word or obs.in_mid_sentence
            ):
                rejected_mid_utterance += 1
            continue

        matching_gaps = [
            g for g in silence_gaps if (g.start_s - 0.45) <= ts <= (g.end_s + 0.45) and g.duration_s >= 0.25
        ]
        matching_sentences = [sb for sb in sentence_boundaries if abs(sb.timestamp_s - ts) <= 0.50]

        # Never cut mid-word or mid-sentence when speech timeline cues exist.
        if has_speech_timeline and not matching_gaps and not matching_sentences:
            rejected_mid_utterance += 1
            continue

        if _is_in_blackout(ts, video_duration_s, cfg, baked_sponsor_reads):
            excluded_blackout += 1
            continue

        matching_transitions = [tr for tr in scene_transitions if abs(tr.timestamp_s - ts) <= 0.55]
        matching_chapters = [ch for ch in chapter_starts if abs(ch.timestamp_s - ts) <= 0.55]

        signals: list[str] = []
        naturalness = 0.0
        best_silence_dur = 0.0

        if matching_gaps:
            signals.append("silence_gap")
            best_gap = max(matching_gaps, key=lambda g: g.duration_s)
            best_silence_dur = round(best_gap.duration_s, 3)
            dur_factor = min(1.0, best_gap.duration_s / 0.80)
            quiet_factor = min(1.0, abs(best_gap.rms_dbfs) / 45.0)
            naturalness += 0.35 * dur_factor * quiet_factor

        if matching_sentences:
            signals.append("sentence_boundary")
            best_sb = max(matching_sentences, key=lambda sb: sb.pause_after_s)
            pause_factor = min(1.0, 0.50 + best_sb.pause_after_s)
            naturalness += 0.30 * pause_factor

        if matching_transitions:
            signals.append("scene_transition")
            best_tr = max(matching_transitions, key=lambda tr: tr.visual_cut_strength)
            naturalness += 0.20 * best_tr.visual_cut_strength

        if matching_chapters:
            signals.append("chapter_start")
            naturalness += 0.15

        naturalness = round(min(1.0, naturalness), 6)
        if naturalness < cfg.naturalness_quality_floor:
            continue

        survival_s_t = round(_interpolate_retention(ts, video_duration_s, retention_curve), 6)
        expected_rpm = round(
            cfg.base_ad_cpm_usd * cfg.fill_rate * survival_s_t * (0.60 + 0.40 * naturalness),
            6,
        )
        scored_candidates.append(
            PlannedMidrollBreak(
                break_index=0,
                timestamp_s=round(ts, 3),
                naturalness_score=naturalness,
                retention_survival_s_t=survival_s_t,
                expected_break_rpm_usd=expected_rpm,
                matched_signals=tuple(signals),
                silence_duration_s=best_silence_dur,
            )
        )

    n_cand = len(scored_candidates)
    if n_cand == 0:
        return MidrollBreakPlan(
            video_id=video_id,
            video_duration_s=round(video_duration_s, 3),
            midroll_eligible=True,
            breaks=(),
            total_expected_ad_rpm_usd=0.0,
            evaluated_candidate_count=0,
            rejected_mid_utterance_count=rejected_mid_utterance,
            excluded_blackout_count=excluded_blackout,
        )

    timestamps = [cand.timestamp_s for cand in scored_candidates]
    weights = [cand.expected_break_rpm_usd for cand in scored_candidates]
    min_gap = cfg.min_gap_between_breaks_s

    # prev_compat[i] = largest index p < i with timestamps[i] - timestamps[p] >= min_gap (or -1).
    prev_compat: list[int] = []
    for i, ts_i in enumerate(timestamps):
        cutoff = ts_i - min_gap + 1e-9
        p = bisect.bisect_right(timestamps, cutoff, 0, i) - 1
        prev_compat.append(p)

    selected_indices: list[int] = []
    if cfg.max_breaks is None or cfg.max_breaks >= n_cand:
        dp = [0.0] * n_cand
        take = [False] * n_cand
        for i in range(n_cand):
            incl = weights[i] + (dp[prev_compat[i]] if prev_compat[i] >= 0 else 0.0)
            excl = dp[i - 1] if i > 0 else 0.0
            if incl > excl + 1e-12:
                dp[i] = incl
                take[i] = True
            else:
                dp[i] = excl
                take[i] = False

        cursor = n_cand - 1
        while cursor >= 0:
            if take[cursor]:
                selected_indices.append(cursor)
                cursor = prev_compat[cursor]
            else:
                cursor -= 1
        selected_indices.reverse()
    else:
        max_k = cfg.max_breaks
        dp_2d = [[0.0] * n_cand for _ in range(max_k + 1)]
        take_2d = [[False] * n_cand for _ in range(max_k + 1)]
        for k in range(1, max_k + 1):
            for i in range(n_cand):
                prev_val = dp_2d[k - 1][prev_compat[i]] if prev_compat[i] >= 0 else 0.0
                incl = weights[i] + prev_val
                excl = dp_2d[k][i - 1] if i > 0 else 0.0
                if incl > excl + 1e-12:
                    dp_2d[k][i] = incl
                    take_2d[k][i] = True
                else:
                    dp_2d[k][i] = excl
                    take_2d[k][i] = False

        best_k = max(range(1, max_k + 1), key=lambda k: dp_2d[k][n_cand - 1])
        cur_k = best_k
        cur_i = n_cand - 1
        while cur_k >= 1 and cur_i >= 0:
            if take_2d[cur_k][cur_i]:
                selected_indices.append(cur_i)
                cur_i = prev_compat[cur_i]
                cur_k -= 1
            else:
                cur_i -= 1
        selected_indices.reverse()

    final_breaks = tuple(
        scored_candidates[idx].model_copy(update={"break_index": rank}) for rank, idx in enumerate(selected_indices)
    )
    total_rpm = round(sum(b.expected_break_rpm_usd for b in final_breaks), 6)

    return MidrollBreakPlan(
        video_id=video_id,
        video_duration_s=round(video_duration_s, 3),
        midroll_eligible=True,
        breaks=final_breaks,
        total_expected_ad_rpm_usd=total_rpm,
        evaluated_candidate_count=n_cand,
        rejected_mid_utterance_count=rejected_mid_utterance,
        excluded_blackout_count=excluded_blackout,
    )


def _tokenize_keywords(text: str, extra_keywords: Sequence[str] = ()) -> set[str]:
    tokens = set(_WORD_RE.findall(text.lower()))
    for kw in extra_keywords:
        tokens.update(_WORD_RE.findall(kw.lower()))
    return tokens


def select_sponsor_integration_slot(
    *,
    video_id: str,
    total_duration_s: float,
    scenes: Sequence[TimelineSceneSegment],
    sponsor_brief: SponsorReadBrief,
    max_sponsor_share: float = 0.20,
) -> SponsorIntegrationSlot:
    """Select optimal pre_mid (20%..40%) or mid_late (55%..75%) narrative boundary for a baked-in sponsor read."""
    if not video_id.strip():
        raise SponsorMidrollValidationError("video_id must not be empty.")
    if not math.isfinite(total_duration_s) or total_duration_s <= 0.0:
        raise SponsorMidrollValidationError("total_duration_s must be finite and > 0.0.")
    if not math.isfinite(max_sponsor_share) or not (0.0 < max_sponsor_share <= 0.50):
        raise SponsorMidrollValidationError("max_sponsor_share must be in (0.0, 0.50].")
    if not scenes:
        raise SponsorMidrollValidationError("scenes must contain at least one TimelineSceneSegment.")

    sponsor_share = sponsor_brief.sponsor_duration_s / total_duration_s
    if sponsor_share > max_sponsor_share + 1e-9:
        raise SponsorMidrollValidationError(
            f"Sponsor duration share {sponsor_share:.4f} exceeds max_sponsor_share={max_sponsor_share:.2f}."
        )

    ordered_scenes = sorted(scenes, key=lambda sc: (sc.start_s, sc.end_s))
    for prev_sc, next_sc in zip(ordered_scenes, ordered_scenes[1:], strict=False):
        if next_sc.start_s < prev_sc.end_s - 1e-6:
            raise SponsorMidrollValidationError("TimelineSceneSegment entries must not overlap.")

    sponsor_kw_map: dict[str, set[str]] = {}
    all_sponsor_tokens: set[str] = set()
    for raw_kw in sponsor_brief.value_prop_keywords:
        clean = raw_kw.strip().lower()
        if clean:
            toks = set(_WORD_RE.findall(clean))
            if toks:
                sponsor_kw_map[clean] = toks
                all_sponsor_tokens.update(toks)

    best_choice: SponsorIntegrationSlot | None = None

    for idx, sc in enumerate(ordered_scenes):
        if not sc.ends_on_sentence_boundary:
            continue
        if sc.end_s > total_duration_s + 1e-6:
            continue

        frac = sc.end_s / total_duration_s
        zone: Literal["pre_mid", "mid_late"] | None = None
        if 0.20 - 1e-9 <= frac <= 0.40 + 1e-9:
            zone = "pre_mid"
        elif 0.55 - 1e-9 <= frac <= 0.75 + 1e-9:
            zone = "mid_late"

        if zone is None:
            continue
        if sponsor_brief.preferred_zone != "auto" and zone != sponsor_brief.preferred_zone:
            continue

        following_sc = ordered_scenes[idx + 1] if (idx + 1) < len(ordered_scenes) else None
        scene_tokens = _tokenize_keywords(sc.transcript_text, sc.topic_keywords)

        matched_keywords: list[str] = []
        for kw_label, kw_toks in sponsor_kw_map.items():
            if kw_toks.issubset(scene_tokens):
                matched_keywords.append(kw_label)

        kw_recall = len(matched_keywords) / max(1, len(sponsor_kw_map))
        token_overlap = len(scene_tokens & all_sponsor_tokens) / max(1, len(all_sponsor_tokens))
        topical_score = round(min(1.0, 0.70 * kw_recall + 0.30 * token_overlap), 6)

        center_target = 0.30 if zone == "pre_mid" else 0.65
        zone_half_width = 0.10
        zone_center_score = max(0.0, 1.0 - min(1.0, abs(frac - center_target) / zone_half_width))

        composite = round(
            0.55 * topical_score + 0.35 * sc.retention_stability + 0.10 * zone_center_score,
            6,
        )

        insert_at_s = round(sc.end_s, 3)
        resume_story_at_s = round(insert_at_s + sponsor_brief.sponsor_duration_s, 3)
        chapter_label = (
            sponsor_brief.chapter_label_override.strip()
            if sponsor_brief.chapter_label_override and sponsor_brief.chapter_label_override.strip()
            else f"Sponsored: {sponsor_brief.brand_name} ({sponsor_brief.product_name})"
        )
        next_topic = (
            following_sc.chapter_title.strip()
            if following_sc and following_sc.chapter_title.strip()
            else "the next benchmark breakdown"
        )
        bridge_topic = matched_keywords[0] if matched_keywords else (sc.chapter_title.strip() or "that workflow")
        skip_guard_hook = (
            f"Right after this {int(round(sponsor_brief.sponsor_duration_s))}s look at how "
            f"{sponsor_brief.brand_name} handles {bridge_topic}, we jump straight into {next_topic}."
        )

        candidate_slot = SponsorIntegrationSlot(
            video_id=video_id,
            sponsor_id=sponsor_brief.sponsor_id,
            brand_name=sponsor_brief.brand_name,
            selected_zone=zone,
            preceding_scene_id=sc.scene_id,
            following_scene_id=following_sc.scene_id if following_sc else None,
            insert_at_s=insert_at_s,
            resume_story_at_s=resume_story_at_s,
            sponsor_duration_s=round(sponsor_brief.sponsor_duration_s, 3),
            total_duration_with_sponsor_s=round(total_duration_s + sponsor_brief.sponsor_duration_s, 3),
            sponsor_share=round(sponsor_share, 6),
            topical_transition_score=topical_score,
            retention_stability_score=round(sc.retention_stability, 6),
            composite_slot_score=composite,
            matched_bridge_keywords=tuple(sorted(matched_keywords)),
            chapter_label=chapter_label,
            skip_ahead_guard_hook=skip_guard_hook,
        )

        if best_choice is None or candidate_slot.composite_slot_score > best_choice.composite_slot_score:
            best_choice = candidate_slot

    if best_choice is None:
        raise SponsorMidrollValidationError(
            "No eligible sentence-aligned scene boundary found within pre_mid (20%..40%) or mid_late (55%..75%)."
        )

    return best_choice


def _normalize_domain(domain: str) -> str:
    cleaned = domain.strip().lower()
    if cleaned.startswith("https://"):
        cleaned = cleaned[8:]
    elif cleaned.startswith("http://"):
        cleaned = cleaned[7:]
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned.rstrip("/")


def _contains_term(haystack: str, needle: str) -> bool:
    clean = needle.strip()
    if not clean:
        return False
    pattern = re.compile(r"(?<![a-z0-9])" + re.escape(clean.lower()) + r"(?![a-z0-9])")
    return bool(pattern.search(haystack.lower()))


def _find_competitor_mentions(
    text: str,
    comp_domains_norm: dict[str, str],
    comp_names_lower: dict[str, str],
    kind: Literal["competitor_script_mention", "competitor_description_mention"],
    surface_label: str,
) -> list[ExclusivityViolation]:
    found: list[ExclusivityViolation] = []
    scrubbed_text = text.lower()
    for dom_key, dom_label in comp_domains_norm.items():
        if _contains_term(scrubbed_text, dom_key):
            found.append(
                ExclusivityViolation(
                    kind=kind,
                    conflicting_brand=dom_label,
                    detail=f"Competitor '{dom_label}' appears in video {surface_label}.",
                )
            )
            scrubbed_text = scrubbed_text.replace(dom_key, " ")
    for name_key, name_label in comp_names_lower.items():
        if _contains_term(scrubbed_text, name_key):
            found.append(
                ExclusivityViolation(
                    kind=kind,
                    conflicting_brand=name_label,
                    detail=f"Competitor '{name_label}' appears in video {surface_label}.",
                )
            )
    return found


def _has_clear_spoken_ftc_disclosure(spoken_text: str) -> bool:
    lowered = spoken_text.strip().lower()
    if not lowered:
        return False
    if any(phrase in lowered for phrase in _FTC_EXPLICIT_PHRASES):
        return True
    return bool(_FTC_HASHTAG_RE.search(lowered))


def audit_sponsor_deal_compliance(
    *,
    video_id: str,
    deal: SponsorDealContract,
    disclosure: PaidPromotionDisclosureSpec,
    script_text: str,
    description_text: str = "",
    channel_ledger: Sequence[ChannelLedgerEntry] = (),
    raise_on_violation: bool = True,
) -> SponsorComplianceAuditReport:
    """Audit category/competitor exclusivity windows (409) and YouTube/FTC paid-promotion rules (422)."""
    if not video_id.strip():
        raise SponsorMidrollValidationError("video_id must not be empty.")

    excl_violations: list[ExclusivityViolation] = []
    deal_cat = deal.category_slug.strip().lower()
    deal_brand_lower = deal.brand_name.strip().lower()
    deal_domain_norm = _normalize_domain(deal.brand_domain)
    comp_names_lower = {n.strip().lower(): n.strip() for n in deal.competitor_brand_names if n.strip()}
    comp_domains_norm = {_normalize_domain(d): d.strip() for d in deal.competitor_brand_domains if d.strip()}

    for entry in channel_ledger:
        if entry.channel_id != deal.channel_id or entry.video_id == video_id:
            continue
        if entry.status == "draft":
            continue

        days_apart = abs((entry.publish_date - deal.target_publish_date).days)
        if days_apart > deal.exclusivity_window_days:
            continue

        entry_brand_lower = entry.sponsor_brand_name.strip().lower()
        entry_domain_norm = _normalize_domain(entry.sponsor_brand_domain)
        is_same_sponsor = entry_brand_lower == deal_brand_lower or entry_domain_norm == deal_domain_norm
        if is_same_sponsor:
            continue

        if entry_brand_lower in comp_names_lower or entry_domain_norm in comp_domains_norm:
            excl_violations.append(
                ExclusivityViolation(
                    kind="competitor_ledger_conflict",
                    conflicting_video_id=entry.video_id,
                    conflicting_brand=entry.sponsor_brand_name,
                    days_apart=days_apart,
                    detail=(
                        f"Competing sponsor '{entry.sponsor_brand_name}' on video '{entry.video_id}' "
                        f"is {days_apart}d from target publish date (window +- {deal.exclusivity_window_days}d)."
                    ),
                )
            )
        elif entry.category_slug.strip().lower() == deal_cat:
            excl_violations.append(
                ExclusivityViolation(
                    kind="category_window_conflict",
                    conflicting_video_id=entry.video_id,
                    conflicting_brand=entry.sponsor_brand_name,
                    days_apart=days_apart,
                    detail=(
                        f"Category '{deal.category_slug}' deal with '{entry.sponsor_brand_name}' on video "
                        f"'{entry.video_id}' lands within {days_apart}d "
                        f"(exclusivity +- {deal.exclusivity_window_days}d)."
                    ),
                )
            )

    excl_violations.extend(
        _find_competitor_mentions(
            script_text,
            comp_domains_norm,
            comp_names_lower,
            "competitor_script_mention",
            "narration script",
        )
    )
    excl_violations.extend(
        _find_competitor_mentions(
            description_text,
            comp_domains_norm,
            comp_names_lower,
            "competitor_description_mention",
            "description",
        )
    )

    ftc_issues: list[FtcComplianceIssue] = []
    if not disclosure.youtube_paid_product_placement_flag:
        ftc_issues.append(
            FtcComplianceIssue(
                code="missing_youtube_paid_placement_flag",
                detail="YouTube API paidProductPlacement=True flag is mandatory for sponsored uploads.",
            )
        )

    overlay_lower = disclosure.onscreen_overlay_text.strip().lower()
    has_valid_overlay_label = (
        "includes paid promotion" in overlay_lower
        or "paid promotion" in overlay_lower
        or bool(_FTC_HASHTAG_RE.search(" " + overlay_lower))
    )
    if not disclosure.onscreen_paid_promotion_overlay or not has_valid_overlay_label:
        ftc_issues.append(
            FtcComplianceIssue(
                code="missing_onscreen_paid_promotion_overlay",
                detail='On-screen "Includes paid promotion" disclosure overlay must be enabled.',
            )
        )
    elif disclosure.onscreen_overlay_offset_s > 5.0:
        ftc_issues.append(
            FtcComplianceIssue(
                code="late_onscreen_paid_promotion_overlay",
                detail=(
                    f"On-screen disclosure appears at {disclosure.onscreen_overlay_offset_s:.2f}s; "
                    "must appear within the first 5.0s of the sponsor read."
                ),
            )
        )

    if disclosure.spoken_disclosure_offset_s > 5.0:
        ftc_issues.append(
            FtcComplianceIssue(
                code="late_spoken_ftc_disclosure",
                detail=(
                    f"Spoken FTC disclosure occurs at {disclosure.spoken_disclosure_offset_s:.2f}s; "
                    "must occur within the first 5.0s of the sponsor segment."
                ),
            )
        )

    if not _has_clear_spoken_ftc_disclosure(disclosure.spoken_disclosure_text):
        ftc_issues.append(
            FtcComplianceIssue(
                code="ambiguous_or_missing_spoken_ftc_disclosure",
                detail=(
                    "Spoken FTC disclosure must unambiguously state material connection "
                    '(e.g., "sponsored by", "partnered with", "paid promotion", or "#ad").'
                ),
            )
        )

    exclusivity_ok = len(excl_violations) == 0
    ftc_ok = len(ftc_issues) == 0
    verdict: Literal["PASS", "BLOCK"] = "PASS" if (exclusivity_ok and ftc_ok) else "BLOCK"

    report = SponsorComplianceAuditReport(
        deal_id=deal.deal_id,
        video_id=video_id,
        verdict=verdict,
        exclusivity_ok=exclusivity_ok,
        ftc_disclosure_ok=ftc_ok,
        exclusivity_violations=tuple(excl_violations),
        ftc_issues=tuple(ftc_issues),
    )

    if raise_on_violation:
        if not exclusivity_ok:
            raise SponsorExclusivityConflictError(
                excl_violations[0].detail,
                report=report,
            )
        if not ftc_ok:
            raise SponsorMidrollValidationError(
                ftc_issues[0].detail,
                report=report,
            )

    return report


def _normalize_key_bytes(signing_key: bytes | str) -> bytes:
    raw = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(raw) < 16:
        raise SponsorMidrollValidationError("HMAC signing_key must be at least 16 bytes.")
    return raw


def _canonical_receipt_payload(
    *,
    slot_plan_id: str,
    tenant_id: str,
    channel_id: str,
    video_id: str,
    deal_id: str,
    category_slug: str,
    publish_date: str,
    exclusivity_window_days: int,
    sponsor_insert_at_s: float,
    sponsor_resume_at_s: float,
    midroll_timestamps_s: Sequence[float],
    total_expected_ad_rpm_usd: float,
    compliance_verdict: str,
    created_at_utc: str,
) -> bytes:
    body = {
        "slot_plan_id": slot_plan_id,
        "tenant_id": tenant_id,
        "channel_id": channel_id,
        "video_id": video_id,
        "deal_id": deal_id,
        "category_slug": category_slug,
        "publish_date": publish_date,
        "exclusivity_window_days": exclusivity_window_days,
        "sponsor_insert_at_s": round(float(sponsor_insert_at_s), 6),
        "sponsor_resume_at_s": round(float(sponsor_resume_at_s), 6),
        "midroll_timestamps_s": [round(float(t), 6) for t in midroll_timestamps_s],
        "total_expected_ad_rpm_usd": round(float(total_expected_ad_rpm_usd), 6),
        "compliance_verdict": compliance_verdict,
        "created_at_utc": created_at_utc,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_monetization_slot_receipt(
    receipt: MonetizationSlotReceipt,
    *,
    signing_key: bytes | str,
) -> bool:
    """Verify canonical SHA-256 payload digest and HMAC-SHA256 signature on a MonetizationSlotReceipt."""
    key_bytes = _normalize_key_bytes(signing_key)
    canonical = _canonical_receipt_payload(
        slot_plan_id=receipt.slot_plan_id,
        tenant_id=receipt.tenant_id,
        channel_id=receipt.channel_id,
        video_id=receipt.video_id,
        deal_id=receipt.deal_id,
        category_slug=receipt.category_slug,
        publish_date=receipt.publish_date,
        exclusivity_window_days=receipt.exclusivity_window_days,
        sponsor_insert_at_s=receipt.sponsor_insert_at_s,
        sponsor_resume_at_s=receipt.sponsor_resume_at_s,
        midroll_timestamps_s=receipt.midroll_timestamps_s,
        total_expected_ad_rpm_usd=receipt.total_expected_ad_rpm_usd,
        compliance_verdict=receipt.compliance_verdict,
        created_at_utc=receipt.created_at_utc,
    )
    expected_sha = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(receipt.payload_sha256, expected_sha):
        raise SponsorMidrollValidationError("MonetizationSlotReceipt payload_sha256 mismatch (tampered payload).")

    expected_mac = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(receipt.hmac_sha256, expected_mac):
        raise SponsorMidrollValidationError("MonetizationSlotReceipt hmac_sha256 verification failed.")

    return True


def _assert_safe_sqlite_path(db_path: Path) -> None:
    raw_path = Path(db_path)
    if raw_path.is_symlink():
        raise SponsorMidrollValidationError(f"Refusing symlinked SQLite database path: {raw_path}")

    for ancestor in (raw_path.parent, *raw_path.parent.parents):
        if ancestor.is_symlink():
            raise SponsorMidrollValidationError(f"Refusing symlinked parent directory: {ancestor}")

    raw_path.parent.mkdir(parents=True, exist_ok=True)

    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{raw_path}{suffix}")
        if candidate.is_symlink():
            raise SponsorMidrollValidationError(f"Refusing symlinked SQLite file/sidecar: {candidate}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(raw_path), flags, 0o600)
    except OSError as exc:
        raise SponsorMidrollValidationError(f"Unsafe or inaccessible SQLite database path: {raw_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SponsorMidrollValidationError(f"SQLite path must be a regular file: {raw_path}")
    finally:
        os.close(fd)


class SponsorMidrollStore:
    """SQLite WAL store for channel sponsor commitments, mid-roll cue sheets, and HMAC receipts."""

    def __init__(self, db_path: Path | str, *, signing_key: bytes | str) -> None:
        self._db_path = Path(db_path)
        self._signing_material = _normalize_key_bytes(signing_key)
        _assert_safe_sqlite_path(self._db_path)
        self._init_schema()

    def __repr__(self) -> str:
        return f"SponsorMidrollStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_MARKER!r})"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def inspect_connection_pragmas(self) -> dict[str, int | str]:
        """Return active SQLite WAL, busy_timeout, and foreign_keys pragmas on a store connection."""
        conn = self._connect()
        try:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {
                "journal_mode": journal_mode,
                "busy_timeout": busy_timeout,
                "foreign_keys": foreign_keys,
            }
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_SQL_CREATE_COMMITMENTS)
            conn.execute(_SQL_CREATE_MIDROLL_CUES)
            conn.execute(_SQL_CREATE_CHANNEL_IDX)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _compute_request_digest(
        *,
        slot_plan_id: str,
        deal: SponsorDealContract,
        disclosure: PaidPromotionDisclosureSpec,
        sponsor_slot: SponsorIntegrationSlot,
        midroll_plan: MidrollBreakPlan,
        script_text: str,
        description_text: str,
    ) -> str:
        envelope = {
            "slot_plan_id": slot_plan_id,
            "deal": deal.model_dump(mode="json"),
            "disclosure": disclosure.model_dump(mode="json"),
            "sponsor_slot": sponsor_slot.model_dump(mode="json"),
            "midroll_plan": midroll_plan.model_dump(mode="json"),
            "script_text": script_text,
            "description_text": description_text,
        }
        encoded = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def commit_monetization_plan(
        self,
        *,
        tenant_id: str,
        slot_plan_id: str,
        idempotency_key: str,
        deal: SponsorDealContract,
        disclosure: PaidPromotionDisclosureSpec,
        sponsor_slot: SponsorIntegrationSlot,
        midroll_plan: MidrollBreakPlan,
        script_text: str,
        description_text: str = "",
        sponsor_exclusion_buffer_s: float = 60.0,
    ) -> PersistedMonetizationPlan:
        """Atomically validate exclusivity + FTC compliance and persist a signed monetization plan."""
        if not tenant_id.strip() or not slot_plan_id.strip() or not idempotency_key.strip():
            raise SponsorMidrollValidationError("tenant_id, slot_plan_id, and idempotency_key must be non-empty.")
        if sponsor_slot.video_id != midroll_plan.video_id:
            raise SponsorMidrollValidationError("sponsor_slot.video_id and midroll_plan.video_id must match.")
        if sponsor_exclusion_buffer_s < 60.0:
            raise SponsorMidrollValidationError("sponsor_exclusion_buffer_s must be >= 60.0s.")

        for brk in midroll_plan.breaks:
            if (
                (sponsor_slot.insert_at_s - sponsor_exclusion_buffer_s)
                <= brk.timestamp_s
                <= (sponsor_slot.resume_story_at_s + sponsor_exclusion_buffer_s)
            ):
                raise SponsorMidrollValidationError(
                    f"Mid-roll break at {brk.timestamp_s:.2f}s violates +- {sponsor_exclusion_buffer_s:.1f}s "
                    "exclusion buffer around baked-in sponsor slot."
                )

        req_digest = self._compute_request_digest(
            slot_plan_id=slot_plan_id,
            deal=deal,
            disclosure=disclosure,
            sponsor_slot=sponsor_slot,
            midroll_plan=midroll_plan,
            script_text=script_text,
            description_text=description_text,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            idem_row = conn.execute(_SQL_SELECT_BY_IDEM, (tenant_id, idempotency_key)).fetchone()
            if idem_row is not None:
                if idem_row["request_sha256"] != req_digest or idem_row["slot_plan_id"] != slot_plan_id:
                    conn.execute("ROLLBACK")
                    raise SponsorSlotConflictError(
                        f"Idempotency key '{idempotency_key}' already bound to a different monetization payload."
                    )
                conn.execute("COMMIT")
                return self.get_monetization_plan(tenant_id=tenant_id, slot_plan_id=slot_plan_id)

            existing_id_row = conn.execute(_SQL_SELECT_EXISTING_PLAN_ID, (slot_plan_id,)).fetchone()
            if existing_id_row is not None:
                conn.execute("ROLLBACK")
                raise SponsorSlotConflictError(f"slot_plan_id '{slot_plan_id}' already exists.")

            ledger_rows = conn.execute(_SQL_SELECT_CHANNEL_LEDGER, (tenant_id, deal.channel_id)).fetchall()
            persisted_ledger = [
                ChannelLedgerEntry(
                    video_id=row["video_id"],
                    channel_id=row["channel_id"],
                    publish_date=date.fromisoformat(row["publish_date"]),
                    status="scheduled",
                    sponsor_brand_name=row["brand_name"],
                    sponsor_brand_domain=row["brand_domain"],
                    category_slug=row["category_slug"],
                )
                for row in ledger_rows
            ]

            compliance_report = audit_sponsor_deal_compliance(
                video_id=sponsor_slot.video_id,
                deal=deal,
                disclosure=disclosure,
                script_text=script_text,
                description_text=description_text,
                channel_ledger=persisted_ledger,
                raise_on_violation=True,
            )

            created_at_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            publish_date_iso = deal.target_publish_date.isoformat()
            midroll_ts = tuple(brk.timestamp_s for brk in midroll_plan.breaks)

            canonical = _canonical_receipt_payload(
                slot_plan_id=slot_plan_id,
                tenant_id=tenant_id,
                channel_id=deal.channel_id,
                video_id=sponsor_slot.video_id,
                deal_id=deal.deal_id,
                category_slug=deal.category_slug,
                publish_date=publish_date_iso,
                exclusivity_window_days=deal.exclusivity_window_days,
                sponsor_insert_at_s=sponsor_slot.insert_at_s,
                sponsor_resume_at_s=sponsor_slot.resume_story_at_s,
                midroll_timestamps_s=midroll_ts,
                total_expected_ad_rpm_usd=midroll_plan.total_expected_ad_rpm_usd,
                compliance_verdict="PASS",
                created_at_utc=created_at_utc,
            )
            payload_sha256 = hashlib.sha256(canonical).hexdigest()
            mac_hex = hmac.new(self._signing_material, canonical, hashlib.sha256).hexdigest()

            receipt = MonetizationSlotReceipt(
                slot_plan_id=slot_plan_id,
                tenant_id=tenant_id,
                channel_id=deal.channel_id,
                video_id=sponsor_slot.video_id,
                deal_id=deal.deal_id,
                category_slug=deal.category_slug,
                publish_date=publish_date_iso,
                exclusivity_window_days=deal.exclusivity_window_days,
                sponsor_insert_at_s=sponsor_slot.insert_at_s,
                sponsor_resume_at_s=sponsor_slot.resume_story_at_s,
                midroll_timestamps_s=midroll_ts,
                total_expected_ad_rpm_usd=midroll_plan.total_expected_ad_rpm_usd,
                compliance_verdict="PASS",
                payload_sha256=payload_sha256,
                hmac_sha256=mac_hex,
                created_at_utc=created_at_utc,
            )

            conn.execute(
                _SQL_INSERT_COMMITMENT,
                (
                    slot_plan_id,
                    tenant_id,
                    deal.channel_id,
                    sponsor_slot.video_id,
                    idempotency_key,
                    req_digest,
                    deal.deal_id,
                    deal.brand_name,
                    deal.brand_domain,
                    deal.category_slug,
                    publish_date_iso,
                    deal.exclusivity_window_days,
                    sponsor_slot.insert_at_s,
                    sponsor_slot.resume_story_at_s,
                    midroll_plan.total_expected_ad_rpm_usd,
                    "PASS",
                    deal.model_dump_json(),
                    sponsor_slot.model_dump_json(),
                    midroll_plan.model_dump_json(),
                    compliance_report.model_dump_json(),
                    payload_sha256,
                    mac_hex,
                    created_at_utc,
                ),
            )

            for brk in midroll_plan.breaks:
                conn.execute(
                    _SQL_INSERT_CUE,
                    (
                        slot_plan_id,
                        tenant_id,
                        brk.break_index,
                        brk.timestamp_s,
                        brk.naturalness_score,
                        brk.retention_survival_s_t,
                        brk.expected_break_rpm_usd,
                        json.dumps(list(brk.matched_signals)),
                        brk.silence_duration_s,
                    ),
                )

            conn.execute("COMMIT")
            return PersistedMonetizationPlan(
                slot_plan_id=slot_plan_id,
                tenant_id=tenant_id,
                channel_id=deal.channel_id,
                video_id=sponsor_slot.video_id,
                idempotency_key=idempotency_key,
                deal=deal,
                sponsor_slot=sponsor_slot,
                midroll_plan=midroll_plan,
                compliance_report=compliance_report,
                receipt=receipt,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_monetization_plan(
        self,
        *,
        tenant_id: str,
        slot_plan_id: str,
        verify_receipt: bool = True,
    ) -> PersistedMonetizationPlan:
        """Load a tenant-scoped PersistedMonetizationPlan and verify its HMAC receipt (422 on tamper)."""
        conn = self._connect()
        try:
            row = conn.execute(_SQL_SELECT_PLAN, (tenant_id, slot_plan_id)).fetchone()
            if row is None:
                raise SponsorSlotNotFoundError(
                    f"Monetization plan '{slot_plan_id}' not found for tenant '{tenant_id}'."
                )
            cue_rows = conn.execute(_SQL_SELECT_CUES_FOR_PLAN, (tenant_id, slot_plan_id)).fetchall()
        finally:
            conn.close()

        midroll_ts = tuple(float(r["timestamp_s"]) for r in cue_rows)
        verdict_val = str(row["compliance_verdict"])
        if verdict_val != "PASS":
            raise SponsorMidrollValidationError("Corrupted compliance_verdict column in sponsor_commitments.")

        receipt = MonetizationSlotReceipt(
            slot_plan_id=row["slot_plan_id"],
            tenant_id=row["tenant_id"],
            channel_id=row["channel_id"],
            video_id=row["video_id"],
            deal_id=row["deal_id"],
            category_slug=row["category_slug"],
            publish_date=row["publish_date"],
            exclusivity_window_days=int(row["exclusivity_window_days"]),
            sponsor_insert_at_s=float(row["sponsor_insert_at_s"]),
            sponsor_resume_at_s=float(row["sponsor_resume_at_s"]),
            midroll_timestamps_s=midroll_ts,
            total_expected_ad_rpm_usd=float(row["total_expected_ad_rpm_usd"]),
            compliance_verdict="PASS",
            payload_sha256=row["payload_sha256"],
            hmac_sha256=row["hmac_sha256"],
            created_at_utc=row["created_at_utc"],
        )

        if verify_receipt:
            verify_monetization_slot_receipt(receipt, signing_key=self._signing_material)

        deal = SponsorDealContract.model_validate_json(row["deal_json"])
        sponsor_slot = SponsorIntegrationSlot.model_validate_json(row["sponsor_slot_json"])
        midroll_plan = MidrollBreakPlan.model_validate_json(row["midroll_plan_json"])
        compliance_report = SponsorComplianceAuditReport.model_validate_json(row["compliance_json"])

        return PersistedMonetizationPlan(
            slot_plan_id=row["slot_plan_id"],
            tenant_id=row["tenant_id"],
            channel_id=row["channel_id"],
            video_id=row["video_id"],
            idempotency_key=row["idempotency_key"],
            deal=deal,
            sponsor_slot=sponsor_slot,
            midroll_plan=midroll_plan,
            compliance_report=compliance_report,
            receipt=receipt,
        )

    def list_channel_commitments(self, *, tenant_id: str, channel_id: str) -> list[ChannelLedgerEntry]:
        """Return chronological scheduled sponsor commitments for a tenant channel."""
        conn = self._connect()
        try:
            rows = conn.execute(_SQL_SELECT_CHANNEL_LEDGER, (tenant_id, channel_id)).fetchall()
        finally:
            conn.close()

        return [
            ChannelLedgerEntry(
                video_id=row["video_id"],
                channel_id=row["channel_id"],
                publish_date=date.fromisoformat(row["publish_date"]),
                status="scheduled",
                sponsor_brand_name=row["brand_name"],
                sponsor_brand_domain=row["brand_domain"],
                category_slug=row["category_slug"],
            )
            for row in rows
        ]


__all__ = [
    "CandidateCutObservation",
    "ChannelLedgerEntry",
    "ChapterStartCue",
    "ExclusivityViolation",
    "FtcComplianceIssue",
    "MidrollBreakPlan",
    "MidrollPolicyConfig",
    "MonetizationSlotReceipt",
    "PaidPromotionDisclosureSpec",
    "PersistedMonetizationPlan",
    "PlannedMidrollBreak",
    "RetentionCurvePoint",
    "SceneTransitionCue",
    "SentenceBoundary",
    "SilenceGap",
    "SponsorComplianceAuditReport",
    "SponsorDealContract",
    "SponsorExclusivityConflictError",
    "SponsorExclusionSpan",
    "SponsorIntegrationSlot",
    "SponsorMidrollError",
    "SponsorMidrollStore",
    "SponsorMidrollValidationError",
    "SponsorReadBrief",
    "SponsorSlotConflictError",
    "SponsorSlotNotFoundError",
    "TimelineSceneSegment",
    "audit_sponsor_deal_compliance",
    "plan_midroll_ad_breaks",
    "select_sponsor_integration_slot",
    "verify_monetization_slot_receipt",
]
