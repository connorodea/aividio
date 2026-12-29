"""Faceless YouTube topic opportunity scorer, cannibalization guard, and production slate ranker.

Implements Lane A98 deliverables using Python 3.13 stdlib and Pydantic only:
1. ``score_topic_opportunity``: Breakout search velocity (``z_velocity`` & EMA slope across
   ``rising_breakout``, ``evergreen_compounding``, ``peaked_fading``, and ``flash_dead_trend``),
   competitor outlier multiplier ``median(video_views / max(channel_median_views, 1000))``, and
   normalized expected net RPM yield.
2. ``check_catalog_cannibalization``: Sublinear TF-IDF cosine similarity + 3-gram character shingle
   Jaccard overlap with cooldown time-decay classifying ``CLEAR``, ``SEQUEL_REFRAME_REQUIRED``,
   and ``CANNIBALIZES_EXISTING``.
3. ``build_ranked_production_slate``: Pillar-diversified, sub-cluster non-adjacent, budget-capped,
   evergreen-balanced ``K``-slot production slate optimizer across Shorts (``9:16``) and Longform (``16:9``).
4. ``TopicOpportunityStore`` & ``TopicSlateReceipt``: SQLite WAL persistence with atomic parallel-worker
   claim locking (``409`` ``TopicAlreadyClaimedError``), idempotent replay, cross-tenant ``404``
   isolation, ``O_NOFOLLOW``/symlink ``422`` guards, and HMAC-SHA256 tamper verification.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import statistics
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

_REDACTED_MARKER = "[REDACTED]"
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WS_RE = re.compile(r"\s+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "why",
        "with",
    }
)

_SQL_CREATE_CATALOG = """
CREATE TABLE IF NOT EXISTS channel_catalog_videos (
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    title_hook TEXT NOT NULL,
    keywords_json TEXT NOT NULL,
    synopsis TEXT NOT NULL,
    term_counts_json TEXT NOT NULL,
    published_days_ago INTEGER NOT NULL,
    status TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (tenant_id, channel_id, video_id)
)
"""

_SQL_CREATE_SCORED_TOPICS = """
CREATE TABLE IF NOT EXISTS scored_topic_candidates (
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    pillar_slug TEXT NOT NULL,
    sub_cluster_slug TEXT NOT NULL,
    target_format TEXT NOT NULL,
    trajectory_regime TEXT NOT NULL,
    opportunity_score REAL NOT NULL,
    production_cost_usd REAL NOT NULL,
    scored_json TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (tenant_id, channel_id, topic_id)
)
"""

_SQL_CREATE_LOCKED_SLATES = """
CREATE TABLE IF NOT EXISTS locked_topic_slates (
    slate_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    slate_json TEXT NOT NULL,
    claimed_topic_ids_json TEXT NOT NULL,
    claimed_sub_clusters_json TEXT NOT NULL,
    total_opportunity_score REAL NOT NULL,
    total_production_cost_usd REAL NOT NULL,
    evergreen_ratio REAL NOT NULL,
    payload_sha256 TEXT NOT NULL,
    hmac_sha256 TEXT NOT NULL,
    locked_at_utc TEXT NOT NULL,
    UNIQUE(tenant_id, idempotency_key)
)
"""

_SQL_CREATE_TOPIC_CLAIMS = """
CREATE TABLE IF NOT EXISTS active_topic_claims (
    slate_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    sub_cluster_slug TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    claimed_at_utc TEXT NOT NULL,
    PRIMARY KEY (slate_id, topic_id),
    UNIQUE (tenant_id, channel_id, topic_id),
    UNIQUE (tenant_id, channel_id, sub_cluster_slug),
    FOREIGN KEY (slate_id) REFERENCES locked_topic_slates(slate_id) ON DELETE CASCADE
)
"""

_SQL_UPSERT_CATALOG = """
INSERT INTO channel_catalog_videos (
    tenant_id,
    channel_id,
    video_id,
    title_hook,
    keywords_json,
    synopsis,
    term_counts_json,
    published_days_ago,
    status,
    updated_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(tenant_id, channel_id, video_id) DO UPDATE SET
    title_hook = excluded.title_hook,
    keywords_json = excluded.keywords_json,
    synopsis = excluded.synopsis,
    term_counts_json = excluded.term_counts_json,
    published_days_ago = excluded.published_days_ago,
    status = excluded.status,
    updated_at_utc = excluded.updated_at_utc
"""

_SQL_SELECT_CATALOG = """
SELECT video_id, title_hook, keywords_json, synopsis, published_days_ago, status
FROM channel_catalog_videos
WHERE tenant_id = ? AND channel_id = ?
ORDER BY published_days_ago ASC, video_id ASC
"""

_SQL_UPSERT_SCORED_TOPIC = """
INSERT INTO scored_topic_candidates (
    tenant_id,
    channel_id,
    topic_id,
    pillar_slug,
    sub_cluster_slug,
    target_format,
    trajectory_regime,
    opportunity_score,
    production_cost_usd,
    scored_json,
    updated_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(tenant_id, channel_id, topic_id) DO UPDATE SET
    pillar_slug = excluded.pillar_slug,
    sub_cluster_slug = excluded.sub_cluster_slug,
    target_format = excluded.target_format,
    trajectory_regime = excluded.trajectory_regime,
    opportunity_score = excluded.opportunity_score,
    production_cost_usd = excluded.production_cost_usd,
    scored_json = excluded.scored_json,
    updated_at_utc = excluded.updated_at_utc
"""

_SQL_SELECT_SLATE_BY_IDEM = """
SELECT slate_id, request_sha256
FROM locked_topic_slates
WHERE tenant_id = ? AND idempotency_key = ?
"""

_SQL_SELECT_EXISTING_SLATE_ID = """
SELECT tenant_id
FROM locked_topic_slates
WHERE slate_id = ?
"""

_SQL_SELECT_EXISTING_CLAIM = """
SELECT slate_id, worker_id, topic_id, sub_cluster_slug
FROM active_topic_claims
WHERE tenant_id = ? AND channel_id = ? AND (topic_id = ? OR sub_cluster_slug = ?)
LIMIT 1
"""

_SQL_INSERT_LOCKED_SLATE = """
INSERT INTO locked_topic_slates (
    slate_id,
    tenant_id,
    channel_id,
    idempotency_key,
    request_sha256,
    worker_id,
    slate_json,
    claimed_topic_ids_json,
    claimed_sub_clusters_json,
    total_opportunity_score,
    total_production_cost_usd,
    evergreen_ratio,
    payload_sha256,
    hmac_sha256,
    locked_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_INSERT_CLAIM = """
INSERT INTO active_topic_claims (
    slate_id,
    tenant_id,
    channel_id,
    topic_id,
    sub_cluster_slug,
    worker_id,
    claimed_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?)
"""

_SQL_SELECT_LOCKED_SLATE = """
SELECT
    slate_id,
    tenant_id,
    channel_id,
    idempotency_key,
    worker_id,
    slate_json,
    claimed_topic_ids_json,
    claimed_sub_clusters_json,
    total_opportunity_score,
    total_production_cost_usd,
    evergreen_ratio,
    payload_sha256,
    hmac_sha256,
    locked_at_utc
FROM locked_topic_slates
WHERE tenant_id = ? AND slate_id = ?
"""

_SQL_DELETE_CLAIMS_FOR_SLATE = """
DELETE FROM active_topic_claims
WHERE tenant_id = ? AND slate_id = ?
"""


TrajectoryRegime = Literal[
    "rising_breakout",
    "evergreen_compounding",
    "peaked_fading",
    "flash_dead_trend",
]
VideoFormat = Literal["longform_16_9", "shorts_9_16"]


class TopicOpportunityError(Exception):
    """Base error for YouTube topic opportunity scoring and slate locking."""

    status_code: int = 400
    code: str = "topic_opportunity_error"

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class TopicScorerValidationError(TopicOpportunityError):
    """Raised on invalid numeric inputs, infeasible slates, tampered receipts, or unsafe DB paths (422)."""

    status_code: int = 422
    code: str = "topic_scorer_validation_error"


class TopicAlreadyClaimedError(TopicOpportunityError):
    """Raised when another worker holds an active claim on a topic or sub-cluster (409)."""

    status_code: int = 409
    code: str = "topic_already_claimed"


class TopicSlateConflictError(TopicOpportunityError):
    """Raised on mismatched idempotency replay or duplicate slate identifier conflict (409)."""

    status_code: int = 409
    code: str = "topic_slate_conflict"


class TopicSlateNotFoundError(TopicOpportunityError):
    """Raised when a locked topic slate does not exist for the requesting tenant (404)."""

    status_code: int = 404
    code: str = "topic_slate_not_found"


class CompetitorSerpObservation(BaseModel):
    """Observed view performance of a recent competing SERP or suggested video."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    video_views: int
    channel_median_views: int
    published_days_ago: int = 14

    @model_validator(mode="after")
    def _validate_obs(self) -> CompetitorSerpObservation:
        if not self.video_id.strip():
            raise TopicScorerValidationError("CompetitorSerpObservation video_id must be non-empty.")
        if self.video_views < 0 or self.channel_median_views < 0 or self.published_days_ago < 0:
            raise TopicScorerValidationError("CompetitorSerpObservation counts and age must be >= 0.")
        return self


class TopicOpportunityInput(BaseModel):
    """Input signals for scoring a faceless YouTube topic opportunity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str
    pillar_slug: str
    sub_cluster_slug: str
    title_hook: str
    keywords: tuple[str, ...]
    synopsis: str
    target_format: VideoFormat = "longform_16_9"
    weekly_search_interest: tuple[float, ...]
    competitor_serp: tuple[CompetitorSerpObservation, ...]
    estimated_rpm_usd: float
    format_watch_multiplier: float = 1.0
    production_cost_usd: float = 40.0

    @model_validator(mode="after")
    def _validate_topic_input(self) -> TopicOpportunityInput:
        if (
            not self.topic_id.strip()
            or not self.pillar_slug.strip()
            or not self.sub_cluster_slug.strip()
            or not self.title_hook.strip()
        ):
            raise TopicScorerValidationError("Topic identifiers and title_hook must be non-empty.")
        if len(self.weekly_search_interest) < 3:
            raise TopicScorerValidationError("weekly_search_interest must contain at least 3 weekly observations.")
        for val in self.weekly_search_interest:
            if not math.isfinite(val) or val < 0.0:
                raise TopicScorerValidationError("weekly_search_interest values must be finite and >= 0.0.")
        if not self.competitor_serp:
            raise TopicScorerValidationError("competitor_serp must contain at least 1 observation.")
        for num, label in (
            (self.estimated_rpm_usd, "estimated_rpm_usd"),
            (self.format_watch_multiplier, "format_watch_multiplier"),
            (self.production_cost_usd, "production_cost_usd"),
        ):
            if not math.isfinite(num):
                raise TopicScorerValidationError(f"{label} must be finite (no NaN/Inf).")
        if self.estimated_rpm_usd < 0.0 or self.production_cost_usd < 0.0 or self.format_watch_multiplier <= 0.0:
            raise TopicScorerValidationError(
                "estimated_rpm_usd and production_cost_usd must be >= 0.0; format_watch_multiplier must be > 0.0."
            )
        return self


class ScoredTopicOpportunity(BaseModel):
    """Pure-math topic opportunity score combining breakout velocity, outlier ratio, and net RPM."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str
    pillar_slug: str
    sub_cluster_slug: str
    title_hook: str
    target_format: VideoFormat
    trajectory_regime: TrajectoryRegime
    z_velocity: float
    ema_slope: float
    competitor_outlier_ratio: float
    is_small_channel_outlier: bool
    raw_net_rpm_yield_usd: float
    net_rpm_yield_score: float
    velocity_score: float
    outlier_score: float
    opportunity_score: float


class CatalogVideoRecord(BaseModel):
    """Existing published or in-flight channel video used for cannibalization checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str
    title_hook: str
    keywords: tuple[str, ...] = ()
    synopsis: str = ""
    published_days_ago: int = 0
    status: Literal["published", "in_flight"] = "published"

    @model_validator(mode="after")
    def _validate_catalog_video(self) -> CatalogVideoRecord:
        if not self.video_id.strip() or not self.title_hook.strip():
            raise TopicScorerValidationError("CatalogVideoRecord video_id and title_hook must be non-empty.")
        if self.published_days_ago < 0:
            raise TopicScorerValidationError("published_days_ago must be >= 0.")
        return self


class CannibalizationCheckResult(BaseModel):
    """TF-IDF cosine + 3-gram shingle cannibalization classification against channel catalog."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str
    classification: Literal["CLEAR", "SEQUEL_REFRAME_REQUIRED", "CANNIBALIZES_EXISTING"]
    blocked: bool
    effective_similarity: float
    raw_tfidf_cosine: float
    char_shingle_jaccard_3gram: float
    nearest_catalog_video_id: str | None = None
    nearest_days_ago: int | None = None
    distinct_angle_suggestions: tuple[str, ...] = ()


class CandidateSlateTopic(BaseModel):
    """Scored candidate topic ready for multi-constraint production slate optimization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scored: ScoredTopicOpportunity
    production_cost_usd: float
    cannibalization: CannibalizationCheckResult | None = None

    @model_validator(mode="after")
    def _validate_cost(self) -> CandidateSlateTopic:
        if not math.isfinite(self.production_cost_usd) or self.production_cost_usd < 0.0:
            raise TopicScorerValidationError("production_cost_usd must be finite and >= 0.0.")
        return self


class SlateSlotAssignment(BaseModel):
    """Ordered production slot assignment inside a ranked weekly/monthly slate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_index: int
    topic_id: str
    pillar_slug: str
    sub_cluster_slug: str
    target_format: VideoFormat
    trajectory_regime: TrajectoryRegime
    opportunity_score: float
    production_cost_usd: float


class ProductionSlatePlan(BaseModel):
    """Ordered K-topic production slate satisfying budget, pillar, adjacency, and evergreen constraints."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slate_id: str
    requested_k: int
    slots: tuple[SlateSlotAssignment, ...]
    total_opportunity_score: float
    total_production_cost_usd: float
    production_budget_usd: float
    evergreen_ratio: float
    pillar_counts: dict[str, int]
    format_counts: dict[str, int]


class TopicSlateReceipt(BaseModel):
    """HMAC-SHA256 receipt over a locked production slate and its claimed topic clusters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slate_id: str
    tenant_id: str
    channel_id: str
    claimed_topic_ids: tuple[str, ...]
    claimed_sub_clusters: tuple[str, ...]
    total_opportunity_score: float
    total_production_cost_usd: float
    evergreen_ratio: float
    locked_at_utc: str
    payload_sha256: str
    hmac_sha256: str


class LockedTopicSlateRecord(BaseModel):
    """Hydrated locked production slate and verified HMAC receipt from SQLite WAL storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slate_id: str
    tenant_id: str
    channel_id: str
    idempotency_key: str
    worker_id: str
    slate: ProductionSlatePlan
    receipt: TopicSlateReceipt


def score_topic_opportunity(topic: TopicOpportunityInput) -> ScoredTopicOpportunity:
    """Compute pure-math breakout velocity, competitor outlier multiplier, and expected net RPM score."""
    series = list(topic.weekly_search_interest)
    n_obs = len(series)

    split_idx = n_obs - 2 if n_obs >= 4 else n_obs - 1
    baseline = series[:split_idx]
    recent = series[split_idx:]

    base_mean = statistics.fmean(baseline)
    if len(baseline) >= 2:
        variance = sum((x - base_mean) ** 2 for x in baseline) / len(baseline)
        raw_std = math.sqrt(variance)
    else:
        raw_std = 0.0
    denom_std = max(raw_std, 0.05 * max(base_mean, 1.0))
    recent_mean = statistics.fmean(recent)
    z_velocity = (recent_mean - base_mean) / denom_std

    alpha = 0.45
    ema_vals: list[float] = [series[0]]
    for val in series[1:]:
        ema_vals.append(alpha * val + (1.0 - alpha) * ema_vals[-1])

    lookback = min(3, n_obs)
    overall_mean = max(statistics.fmean(series), 1.0)
    ema_slope = (ema_vals[-1] - ema_vals[-lookback]) / max(1, lookback - 1) / overall_mean

    peak_val = max(series)
    peak_idx = series.index(peak_val)
    tail_val = series[-1]
    median_val = statistics.median(series)
    drop_from_peak = (peak_val - tail_val) / max(peak_val, 1.0)

    regime: TrajectoryRegime
    if (
        peak_idx < n_obs - 1
        and peak_val >= 2.2 * max(median_val, 1.0)
        and drop_from_peak >= 0.65
        and tail_val <= 1.25 * max(series[0], 1.0)
    ):
        regime = "flash_dead_trend"
        vel_score = max(0.0, min(15.0, 15.0 * (1.0 - drop_from_peak)))
    elif peak_idx < n_obs - 1 and drop_from_peak >= 0.25 and ema_slope < -0.04:
        regime = "peaked_fading"
        vel_score = max(18.0, min(42.0, 42.0 * (1.0 - 0.7 * drop_from_peak)))
    elif z_velocity >= 1.75 and ema_slope >= 0.12:
        regime = "rising_breakout"
        vel_score = min(100.0, 76.0 + 24.0 * min(1.0, (z_velocity - 1.75) / 6.0))
    elif ema_slope >= -0.04:
        regime = "evergreen_compounding"
        vel_score = min(84.0, max(60.0, 68.0 + 80.0 * max(0.0, ema_slope)))
    else:
        regime = "peaked_fading"
        vel_score = 30.0

    outlier_ratios = [obs.video_views / max(obs.channel_median_views, 1000) for obs in topic.competitor_serp]
    outlier_median = float(statistics.median(outlier_ratios))
    is_small_outlier = outlier_median >= 3.0
    outlier_score = min(100.0, max(0.0, 100.0 * (math.log1p(outlier_median) / math.log1p(10.0))))

    raw_net_yield = topic.estimated_rpm_usd * topic.format_watch_multiplier - topic.production_cost_usd
    net_rpm_score = min(100.0, max(0.0, 100.0 / (1.0 + math.exp(-raw_net_yield / 25.0))))

    opportunity = min(
        100.0,
        max(0.0, 0.38 * vel_score + 0.37 * outlier_score + 0.25 * net_rpm_score),
    )

    return ScoredTopicOpportunity(
        topic_id=topic.topic_id,
        pillar_slug=topic.pillar_slug,
        sub_cluster_slug=topic.sub_cluster_slug,
        title_hook=topic.title_hook,
        target_format=topic.target_format,
        trajectory_regime=regime,
        z_velocity=round(z_velocity, 6),
        ema_slope=round(ema_slope, 6),
        competitor_outlier_ratio=round(outlier_median, 6),
        is_small_channel_outlier=is_small_outlier,
        raw_net_rpm_yield_usd=round(raw_net_yield, 6),
        net_rpm_yield_score=round(net_rpm_score, 4),
        velocity_score=round(vel_score, 4),
        outlier_score=round(outlier_score, 4),
        opportunity_score=round(opportunity, 4),
    )


def _normalize_term(token: str) -> str:
    if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _extract_term_counts(title_hook: str, keywords: Sequence[str], synopsis: str) -> Counter[str]:
    combined = " ".join([title_hook, *keywords, synopsis]).lower()
    tokens = [_normalize_term(tok) for tok in _TOKEN_RE.findall(combined) if len(tok) >= 2 and tok not in _STOPWORDS]
    return Counter(tokens)


def _extract_char_3grams(title_hook: str, keywords: Sequence[str], synopsis: str) -> set[str]:
    norm = _WS_RE.sub(" ", " ".join([title_hook, *keywords, synopsis]).strip().lower())
    if not norm:
        return set()
    if len(norm) < 3:
        return {norm}
    return {norm[i : i + 3] for i in range(len(norm) - 2)}


def _compute_tfidf_cosine(cand_counts: Counter[str], cat_counts: Counter[str], idf_map: dict[str, float]) -> float:
    if not cand_counts or not cat_counts:
        return 0.0
    cand_weights = {t: (1.0 + math.log(cnt)) * idf_map[t] for t, cnt in cand_counts.items() if cnt > 0}
    cat_weights = {t: (1.0 + math.log(cnt)) * idf_map[t] for t, cnt in cat_counts.items() if cnt > 0}

    dot = sum(w * cat_weights.get(t, 0.0) for t, w in cand_weights.items())
    norm_a = math.sqrt(sum(w * w for w in cand_weights.values()))
    norm_b = math.sqrt(sum(w * w for w in cat_weights.values()))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def check_catalog_cannibalization(
    *,
    topic_id: str,
    title_hook: str,
    keywords: Sequence[str] = (),
    synopsis: str = "",
    catalog: Sequence[CatalogVideoRecord],
    cooldown_days: int = 90,
    allow_explicit_remake: bool = False,
) -> CannibalizationCheckResult:
    """Compare a candidate topic against existing channel videos via sublinear TF-IDF + 3-gram shingle Jaccard."""
    if not topic_id.strip() or not title_hook.strip():
        raise TopicScorerValidationError("topic_id and title_hook must be non-empty.")
    if cooldown_days < 1:
        raise TopicScorerValidationError("cooldown_days must be >= 1.")

    if not catalog:
        return CannibalizationCheckResult(
            topic_id=topic_id,
            classification="CLEAR",
            blocked=False,
            effective_similarity=0.0,
            raw_tfidf_cosine=0.0,
            char_shingle_jaccard_3gram=0.0,
        )

    cand_counts = _extract_term_counts(title_hook, keywords, synopsis)
    cand_shingles = _extract_char_3grams(title_hook, keywords, "")
    cat_docs = [_extract_term_counts(rec.title_hook, rec.keywords, rec.synopsis) for rec in catalog]

    n_docs = len(cat_docs)
    df_counter: Counter[str] = Counter()
    for doc_counts in cat_docs:
        for term in doc_counts:
            df_counter[term] += 1

    all_vocab = set(cand_counts)
    for doc_counts in cat_docs:
        all_vocab.update(doc_counts)
    idf_map = {term: math.log((1.0 + n_docs) / (1.0 + max(df_counter.get(term, 1), 1))) + 1.0 for term in all_vocab}

    best_eff_sim = -1.0
    best_cosine = 0.0
    best_jaccard = 0.0
    best_rec: CatalogVideoRecord | None = None

    for rec, rec_counts in zip(catalog, cat_docs, strict=True):
        cosine = _compute_tfidf_cosine(cand_counts, rec_counts, idf_map)
        rec_shingles = _extract_char_3grams(rec.title_hook, rec.keywords, "")
        union_len = len(cand_shingles | rec_shingles)
        jaccard = (len(cand_shingles & rec_shingles) / union_len) if union_len > 0 else 0.0

        raw_sim = 0.75 * cosine + 0.25 * jaccard
        days_ago = 0 if rec.status == "in_flight" else rec.published_days_ago
        if days_ago <= cooldown_days:
            decay = 1.0 - 0.10 * (days_ago / cooldown_days)
        else:
            decay = math.exp(-1.25 * ((days_ago - cooldown_days) / cooldown_days))

        eff_sim = max(0.0, min(1.0, raw_sim * decay))
        if eff_sim > best_eff_sim:
            best_eff_sim = eff_sim
            best_cosine = cosine
            best_jaccard = jaccard
            best_rec = rec

    assert best_rec is not None
    nearest_days = 0 if best_rec.status == "in_flight" else best_rec.published_days_ago
    within_cooldown = best_rec.status == "in_flight" or nearest_days <= cooldown_days

    if within_cooldown and best_eff_sim > 0.72:
        return CannibalizationCheckResult(
            topic_id=topic_id,
            classification="CANNIBALIZES_EXISTING",
            blocked=not allow_explicit_remake,
            effective_similarity=round(best_eff_sim, 6),
            raw_tfidf_cosine=round(best_cosine, 6),
            char_shingle_jaccard_3gram=round(best_jaccard, 6),
            nearest_catalog_video_id=best_rec.video_id,
            nearest_days_ago=nearest_days,
            distinct_angle_suggestions=(),
        )

    if within_cooldown and best_eff_sim >= 0.45:
        rec_terms = _extract_term_counts(best_rec.title_hook, best_rec.keywords, best_rec.synopsis)
        novel_terms = [t for t in cand_counts if t not in rec_terms]
        focus_term = novel_terms[0] if novel_terms else "production failure modes"
        angles = (
            f"Frame as an explicit Part 2 sequel contrasting '{focus_term}' against '{best_rec.title_hook}'.",
            f"Lead with a real incident postmortem centered on {focus_term} rather than foundational setup.",
            "Convert shared baseline concepts into a <15s recap and dedicate 85% runtime to live benchmarks.",
        )
        return CannibalizationCheckResult(
            topic_id=topic_id,
            classification="SEQUEL_REFRAME_REQUIRED",
            blocked=False,
            effective_similarity=round(best_eff_sim, 6),
            raw_tfidf_cosine=round(best_cosine, 6),
            char_shingle_jaccard_3gram=round(best_jaccard, 6),
            nearest_catalog_video_id=best_rec.video_id,
            nearest_days_ago=nearest_days,
            distinct_angle_suggestions=angles,
        )

    return CannibalizationCheckResult(
        topic_id=topic_id,
        classification="CLEAR",
        blocked=False,
        effective_similarity=round(max(0.0, best_eff_sim), 6),
        raw_tfidf_cosine=round(best_cosine, 6),
        char_shingle_jaccard_3gram=round(best_jaccard, 6),
        nearest_catalog_video_id=best_rec.video_id,
        nearest_days_ago=nearest_days,
        distinct_angle_suggestions=(),
    )


def build_ranked_production_slate(
    *,
    slate_id: str,
    candidates: Sequence[CandidateSlateTopic],
    k: int,
    production_budget_usd: float,
    max_share_per_pillar: float = 0.40,
    evergreen_min_ratio: float = 0.50,
    require_both_formats: bool = True,
) -> ProductionSlatePlan:
    """Select an optimal ordered K-topic production slate subject to budget, pillar, adjacency, and evergreen rules."""
    if not slate_id.strip():
        raise TopicScorerValidationError("slate_id must not be empty.")
    if k < 1:
        raise TopicScorerValidationError("k must be >= 1.")
    if not math.isfinite(production_budget_usd) or production_budget_usd < 0.0:
        raise TopicScorerValidationError("production_budget_usd must be finite and >= 0.0.")
    if not math.isfinite(max_share_per_pillar) or not (0.0 < max_share_per_pillar <= 1.0):
        raise TopicScorerValidationError("max_share_per_pillar must be in (0.0, 1.0].")
    if not math.isfinite(evergreen_min_ratio) or not (0.0 <= evergreen_min_ratio <= 1.0):
        raise TopicScorerValidationError("evergreen_min_ratio must be in [0.0, 1.0].")

    eligible = [
        cand
        for cand in candidates
        if (cand.cannibalization is None or not cand.cannibalization.blocked)
        and cand.scored.trajectory_regime != "flash_dead_trend"
    ]
    seen_ids: set[str] = set()
    deduped: list[CandidateSlateTopic] = []
    for cand in sorted(eligible, key=lambda item: item.scored.opportunity_score, reverse=True):
        if cand.scored.topic_id not in seen_ids:
            seen_ids.add(cand.scored.topic_id)
            deduped.append(cand)

    if len(deduped) < k:
        raise TopicScorerValidationError(
            f"Insufficient non-cannibalizing eligible candidates ({len(deduped)}) to fill k={k} slots."
        )

    pillar_limit = (
        math.floor(max_share_per_pillar * k + 1e-9) if k >= 5 else max(1, math.ceil(max_share_per_pillar * k))
    )
    min_evergreen_count = math.ceil(evergreen_min_ratio * k - 1e-9)

    avail_formats = {c.scored.target_format for c in deduped}
    enforce_dual_format = require_both_formats and k >= 2 and len(avail_formats) >= 2

    n_pool = len(deduped)
    top_scores = [c.scored.opportunity_score for c in deduped]

    best_score = -1.0
    best_sequence: list[int] | None = None

    used = [False] * n_pool
    pillar_counts: dict[str, int] = {}
    current_seq: list[int] = []

    def _search(slot_pos: int, acc_score: float, acc_cost: float, acc_evergreen: int) -> None:
        nonlocal best_score, best_sequence

        rem = k - slot_pos
        if rem == 0:
            if acc_evergreen < min_evergreen_count:
                return
            if enforce_dual_format:
                chosen_fmts = {deduped[idx].scored.target_format for idx in current_seq}
                if len(chosen_fmts) < 2:
                    return
            if acc_score > best_score + 1e-9:
                best_score = acc_score
                best_sequence = list(current_seq)
            return

        # Optimistic upper bound using top `rem` unused scores.
        ub = acc_score
        added = 0
        for idx in range(n_pool):
            if not used[idx]:
                ub += top_scores[idx]
                added += 1
                if added == rem:
                    break
        if added < rem or ub <= best_score + 1e-9:
            return

        # Feasibility check on remaining evergreen quota.
        avail_eg = sum(
            1
            for idx in range(n_pool)
            if not used[idx] and deduped[idx].scored.trajectory_regime == "evergreen_compounding"
        )
        if acc_evergreen + min(rem, avail_eg) < min_evergreen_count:
            return

        prev_sub = deduped[current_seq[-1]].scored.sub_cluster_slug if current_seq else None

        for idx in range(n_pool):
            if used[idx]:
                continue
            cand = deduped[idx]
            new_cost = acc_cost + cand.production_cost_usd
            if new_cost > production_budget_usd + 1e-9:
                continue
            if prev_sub is not None and cand.scored.sub_cluster_slug == prev_sub:
                continue
            pil = cand.scored.pillar_slug
            cur_pil_cnt = pillar_counts.get(pil, 0)
            if cur_pil_cnt + 1 > pillar_limit:
                continue

            used[idx] = True
            pillar_counts[pil] = cur_pil_cnt + 1
            current_seq.append(idx)
            eg_inc = 1 if cand.scored.trajectory_regime == "evergreen_compounding" else 0

            _search(slot_pos + 1, acc_score + cand.scored.opportunity_score, new_cost, acc_evergreen + eg_inc)

            current_seq.pop()
            pillar_counts[pil] = cur_pil_cnt
            used[idx] = False

    _search(0, 0.0, 0.0, 0)

    if best_sequence is None:
        raise TopicScorerValidationError(
            "No feasible K-topic production slate satisfies budget, pillar cap, adjacency, and evergreen rules."
        )

    slots: list[SlateSlotAssignment] = []
    final_pillars: dict[str, int] = {}
    final_formats: dict[str, int] = {}
    eg_total = 0

    for rank, pool_idx in enumerate(best_sequence):
        cand = deduped[pool_idx]
        sc = cand.scored
        slots.append(
            SlateSlotAssignment(
                slot_index=rank,
                topic_id=sc.topic_id,
                pillar_slug=sc.pillar_slug,
                sub_cluster_slug=sc.sub_cluster_slug,
                target_format=sc.target_format,
                trajectory_regime=sc.trajectory_regime,
                opportunity_score=sc.opportunity_score,
                production_cost_usd=round(cand.production_cost_usd, 4),
            )
        )
        final_pillars[sc.pillar_slug] = final_pillars.get(sc.pillar_slug, 0) + 1
        final_formats[sc.target_format] = final_formats.get(sc.target_format, 0) + 1
        if sc.trajectory_regime == "evergreen_compounding":
            eg_total += 1

    total_score = round(sum(s.opportunity_score for s in slots), 4)
    total_cost = round(sum(s.production_cost_usd for s in slots), 4)
    eg_ratio = round(eg_total / k, 6)

    return ProductionSlatePlan(
        slate_id=slate_id,
        requested_k=k,
        slots=tuple(slots),
        total_opportunity_score=total_score,
        total_production_cost_usd=total_cost,
        production_budget_usd=round(production_budget_usd, 4),
        evergreen_ratio=eg_ratio,
        pillar_counts=final_pillars,
        format_counts=final_formats,
    )


def _normalize_key_bytes(signing_key: bytes | str) -> bytes:
    raw = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(raw) < 16:
        raise TopicScorerValidationError("HMAC signing_key must be at least 16 bytes.")
    return raw


def _canonical_slate_receipt_payload(
    *,
    slate_id: str,
    tenant_id: str,
    channel_id: str,
    claimed_topic_ids: Sequence[str],
    claimed_sub_clusters: Sequence[str],
    total_opportunity_score: float,
    total_production_cost_usd: float,
    evergreen_ratio: float,
    locked_at_utc: str,
) -> bytes:
    body = {
        "slate_id": slate_id,
        "tenant_id": tenant_id,
        "channel_id": channel_id,
        "claimed_topic_ids": list(claimed_topic_ids),
        "claimed_sub_clusters": list(claimed_sub_clusters),
        "total_opportunity_score": round(float(total_opportunity_score), 6),
        "total_production_cost_usd": round(float(total_production_cost_usd), 6),
        "evergreen_ratio": round(float(evergreen_ratio), 6),
        "locked_at_utc": locked_at_utc,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_topic_slate_receipt(
    receipt: TopicSlateReceipt,
    *,
    signing_key: bytes | str,
) -> bool:
    """Verify canonical SHA-256 payload digest and HMAC-SHA256 signature on a TopicSlateReceipt."""
    key_bytes = _normalize_key_bytes(signing_key)
    canonical = _canonical_slate_receipt_payload(
        slate_id=receipt.slate_id,
        tenant_id=receipt.tenant_id,
        channel_id=receipt.channel_id,
        claimed_topic_ids=receipt.claimed_topic_ids,
        claimed_sub_clusters=receipt.claimed_sub_clusters,
        total_opportunity_score=receipt.total_opportunity_score,
        total_production_cost_usd=receipt.total_production_cost_usd,
        evergreen_ratio=receipt.evergreen_ratio,
        locked_at_utc=receipt.locked_at_utc,
    )
    expected_sha = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(receipt.payload_sha256, expected_sha):
        raise TopicScorerValidationError("TopicSlateReceipt payload_sha256 mismatch (tampered payload).")

    expected_mac = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(receipt.hmac_sha256, expected_mac):
        raise TopicScorerValidationError("TopicSlateReceipt hmac_sha256 verification failed.")
    return True


def _assert_safe_sqlite_path(db_path: Path) -> None:
    raw_path = Path(db_path)
    if raw_path.is_symlink():
        raise TopicScorerValidationError(f"Refusing symlinked SQLite database path: {raw_path}")

    for ancestor in (raw_path.parent, *raw_path.parent.parents):
        if ancestor.is_symlink():
            raise TopicScorerValidationError(f"Refusing symlinked parent directory: {ancestor}")

    raw_path.parent.mkdir(parents=True, exist_ok=True)

    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{raw_path}{suffix}")
        if candidate.is_symlink():
            raise TopicScorerValidationError(f"Refusing symlinked SQLite file/sidecar: {candidate}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(raw_path), flags, 0o600)
    except OSError as exc:
        raise TopicScorerValidationError(f"Unsafe or inaccessible SQLite database path: {raw_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TopicScorerValidationError(f"SQLite path must be a regular file: {raw_path}")
    finally:
        os.close(fd)


class TopicOpportunityStore:
    """SQLite WAL store for channel catalog terms, scored topics, atomic slate claims, and HMAC receipts."""

    def __init__(self, db_path: Path | str, *, signing_key: bytes | str) -> None:
        self._db_path = Path(db_path)
        self._signing_material = _normalize_key_bytes(signing_key)
        _assert_safe_sqlite_path(self._db_path)
        self._init_schema()

    def __repr__(self) -> str:
        return f"TopicOpportunityStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_MARKER!r})"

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
            conn.execute(_SQL_CREATE_CATALOG)
            conn.execute(_SQL_CREATE_SCORED_TOPICS)
            conn.execute(_SQL_CREATE_LOCKED_SLATES)
            conn.execute(_SQL_CREATE_TOPIC_CLAIMS)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def upsert_catalog_video(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        record: CatalogVideoRecord,
    ) -> None:
        """Persist or update a channel catalog video and its normalized TF term frequency vector."""
        if not _SAFE_ID_RE.match(tenant_id.strip()) or not _SAFE_ID_RE.match(channel_id.strip()):
            raise TopicScorerValidationError("Invalid tenant_id or channel_id format.")
        term_counts = dict(_extract_term_counts(record.title_hook, record.keywords, record.synopsis))
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                _SQL_UPSERT_CATALOG,
                (
                    tenant_id.strip(),
                    channel_id.strip(),
                    record.video_id,
                    record.title_hook,
                    json.dumps(list(record.keywords)),
                    record.synopsis,
                    json.dumps(term_counts, sort_keys=True),
                    record.published_days_ago,
                    record.status,
                    now_iso,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_catalog_videos(self, *, tenant_id: str, channel_id: str) -> list[CatalogVideoRecord]:
        """Return persisted CatalogVideoRecord items for a tenant channel."""
        conn = self._connect()
        try:
            rows = conn.execute(_SQL_SELECT_CATALOG, (tenant_id.strip(), channel_id.strip())).fetchall()
        finally:
            conn.close()

        return [
            CatalogVideoRecord(
                video_id=row["video_id"],
                title_hook=row["title_hook"],
                keywords=tuple(json.loads(row["keywords_json"])),
                synopsis=row["synopsis"],
                published_days_ago=int(row["published_days_ago"]),
                status=row["status"],
            )
            for row in rows
        ]

    def save_scored_topic(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        scored: ScoredTopicOpportunity,
        production_cost_usd: float,
    ) -> None:
        """Persist a scored topic candidate for a tenant channel."""
        if not _SAFE_ID_RE.match(tenant_id.strip()) or not _SAFE_ID_RE.match(channel_id.strip()):
            raise TopicScorerValidationError("Invalid tenant_id or channel_id format.")
        if not math.isfinite(production_cost_usd) or production_cost_usd < 0.0:
            raise TopicScorerValidationError("production_cost_usd must be finite and >= 0.0.")
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                _SQL_UPSERT_SCORED_TOPIC,
                (
                    tenant_id.strip(),
                    channel_id.strip(),
                    scored.topic_id,
                    scored.pillar_slug,
                    scored.sub_cluster_slug,
                    scored.target_format,
                    scored.trajectory_regime,
                    scored.opportunity_score,
                    production_cost_usd,
                    scored.model_dump_json(),
                    now_iso,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _compute_lock_digest(
        *,
        slate_id: str,
        channel_id: str,
        worker_id: str,
        slate: ProductionSlatePlan,
    ) -> str:
        envelope = {
            "slate_id": slate_id,
            "channel_id": channel_id,
            "worker_id": worker_id,
            "slate": slate.model_dump(mode="json"),
        }
        return hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def lock_production_slate(
        self,
        *,
        tenant_id: str,
        channel_id: str,
        slate_id: str,
        idempotency_key: str,
        worker_id: str,
        slate: ProductionSlatePlan,
    ) -> LockedTopicSlateRecord:
        """Atomically claim all slate topics and sub-clusters (409 on parallel collision) and sign receipt."""
        safe_tenant = tenant_id.strip()
        safe_channel = channel_id.strip()
        safe_slate_id = slate_id.strip()
        safe_worker = worker_id.strip()
        if (
            not _SAFE_ID_RE.match(safe_tenant)
            or not _SAFE_ID_RE.match(safe_channel)
            or not _SAFE_ID_RE.match(safe_slate_id)
            or not safe_worker
            or not idempotency_key.strip()
        ):
            raise TopicScorerValidationError("Invalid tenant_id, channel_id, slate_id, worker_id, or idempotency_key.")
        if slate.slate_id != safe_slate_id:
            raise TopicScorerValidationError("slate_id argument must match slate.slate_id.")

        claimed_topics = tuple(slot.topic_id for slot in slate.slots)
        claimed_clusters = tuple(slot.sub_cluster_slug for slot in slate.slots)
        if len(set(claimed_clusters)) != len(claimed_clusters):
            raise TopicAlreadyClaimedError("Slate contains duplicate sub_cluster_slug entries within the same lock.")

        req_digest = self._compute_lock_digest(
            slate_id=safe_slate_id,
            channel_id=safe_channel,
            worker_id=safe_worker,
            slate=slate,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            idem_row = conn.execute(_SQL_SELECT_SLATE_BY_IDEM, (safe_tenant, idempotency_key)).fetchone()
            if idem_row is not None:
                if idem_row["request_sha256"] != req_digest or idem_row["slate_id"] != safe_slate_id:
                    conn.execute("ROLLBACK")
                    raise TopicSlateConflictError(
                        f"Idempotency key '{idempotency_key}' already bound to a different slate lock payload."
                    )
                conn.execute("COMMIT")
                return self.get_locked_slate(tenant_id=safe_tenant, slate_id=safe_slate_id)

            existing_slate = conn.execute(_SQL_SELECT_EXISTING_SLATE_ID, (safe_slate_id,)).fetchone()
            if existing_slate is not None:
                conn.execute("ROLLBACK")
                raise TopicSlateConflictError(f"slate_id '{safe_slate_id}' already exists.")

            for slot in slate.slots:
                claim_row = conn.execute(
                    _SQL_SELECT_EXISTING_CLAIM,
                    (safe_tenant, safe_channel, slot.topic_id, slot.sub_cluster_slug),
                ).fetchone()
                if claim_row is not None:
                    conn.execute("ROLLBACK")
                    raise TopicAlreadyClaimedError(
                        f"Topic '{slot.topic_id}' or sub-cluster '{slot.sub_cluster_slug}' is already claimed "
                        f"by slate '{claim_row['slate_id']}' (worker '{claim_row['worker_id']}')."
                    )

            locked_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            canonical = _canonical_slate_receipt_payload(
                slate_id=safe_slate_id,
                tenant_id=safe_tenant,
                channel_id=safe_channel,
                claimed_topic_ids=claimed_topics,
                claimed_sub_clusters=claimed_clusters,
                total_opportunity_score=slate.total_opportunity_score,
                total_production_cost_usd=slate.total_production_cost_usd,
                evergreen_ratio=slate.evergreen_ratio,
                locked_at_utc=locked_iso,
            )
            payload_sha256 = hashlib.sha256(canonical).hexdigest()
            mac_hex = hmac.new(self._signing_material, canonical, hashlib.sha256).hexdigest()

            receipt = TopicSlateReceipt(
                slate_id=safe_slate_id,
                tenant_id=safe_tenant,
                channel_id=safe_channel,
                claimed_topic_ids=claimed_topics,
                claimed_sub_clusters=claimed_clusters,
                total_opportunity_score=slate.total_opportunity_score,
                total_production_cost_usd=slate.total_production_cost_usd,
                evergreen_ratio=slate.evergreen_ratio,
                locked_at_utc=locked_iso,
                payload_sha256=payload_sha256,
                hmac_sha256=mac_hex,
            )

            conn.execute(
                _SQL_INSERT_LOCKED_SLATE,
                (
                    safe_slate_id,
                    safe_tenant,
                    safe_channel,
                    idempotency_key,
                    req_digest,
                    safe_worker,
                    slate.model_dump_json(),
                    json.dumps(list(claimed_topics)),
                    json.dumps(list(claimed_clusters)),
                    slate.total_opportunity_score,
                    slate.total_production_cost_usd,
                    slate.evergreen_ratio,
                    payload_sha256,
                    mac_hex,
                    locked_iso,
                ),
            )
            for slot in slate.slots:
                conn.execute(
                    _SQL_INSERT_CLAIM,
                    (
                        safe_slate_id,
                        safe_tenant,
                        safe_channel,
                        slot.topic_id,
                        slot.sub_cluster_slug,
                        safe_worker,
                        locked_iso,
                    ),
                )
            conn.execute("COMMIT")

            return LockedTopicSlateRecord(
                slate_id=safe_slate_id,
                tenant_id=safe_tenant,
                channel_id=safe_channel,
                idempotency_key=idempotency_key,
                worker_id=safe_worker,
                slate=slate,
                receipt=receipt,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_locked_slate(
        self,
        *,
        tenant_id: str,
        slate_id: str,
        verify_receipt: bool = True,
    ) -> LockedTopicSlateRecord:
        """Load a tenant-scoped LockedTopicSlateRecord and verify its HMAC receipt (422 on tamper)."""
        conn = self._connect()
        try:
            row = conn.execute(_SQL_SELECT_LOCKED_SLATE, (tenant_id.strip(), slate_id.strip())).fetchone()
        finally:
            conn.close()

        if row is None:
            raise TopicSlateNotFoundError(f"Locked topic slate '{slate_id}' not found for tenant '{tenant_id}'.")

        receipt = TopicSlateReceipt(
            slate_id=row["slate_id"],
            tenant_id=row["tenant_id"],
            channel_id=row["channel_id"],
            claimed_topic_ids=tuple(json.loads(row["claimed_topic_ids_json"])),
            claimed_sub_clusters=tuple(json.loads(row["claimed_sub_clusters_json"])),
            total_opportunity_score=float(row["total_opportunity_score"]),
            total_production_cost_usd=float(row["total_production_cost_usd"]),
            evergreen_ratio=float(row["evergreen_ratio"]),
            locked_at_utc=row["locked_at_utc"],
            payload_sha256=row["payload_sha256"],
            hmac_sha256=row["hmac_sha256"],
        )
        if verify_receipt:
            verify_topic_slate_receipt(receipt, signing_key=self._signing_material)

        slate = ProductionSlatePlan.model_validate_json(row["slate_json"])
        return LockedTopicSlateRecord(
            slate_id=row["slate_id"],
            tenant_id=row["tenant_id"],
            channel_id=row["channel_id"],
            idempotency_key=row["idempotency_key"],
            worker_id=row["worker_id"],
            slate=slate,
            receipt=receipt,
        )

    def release_slate_claims(self, *, tenant_id: str, slate_id: str) -> int:
        """Release active topic/cluster claims for a completed or cancelled slate (404 if wrong tenant)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(_SQL_SELECT_LOCKED_SLATE, (tenant_id.strip(), slate_id.strip())).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise TopicSlateNotFoundError(f"Locked topic slate '{slate_id}' not found for tenant '{tenant_id}'.")
            cur = conn.execute(_SQL_DELETE_CLAIMS_FOR_SLATE, (tenant_id.strip(), slate_id.strip()))
            conn.execute("COMMIT")
            return int(cur.rowcount)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


__all__ = [
    "CandidateSlateTopic",
    "CannibalizationCheckResult",
    "CatalogVideoRecord",
    "CompetitorSerpObservation",
    "LockedTopicSlateRecord",
    "ProductionSlatePlan",
    "ScoredTopicOpportunity",
    "SlateSlotAssignment",
    "TopicAlreadyClaimedError",
    "TopicOpportunityError",
    "TopicOpportunityInput",
    "TopicOpportunityStore",
    "TopicScorerValidationError",
    "TopicSlateConflictError",
    "TopicSlateNotFoundError",
    "TopicSlateReceipt",
    "TrajectoryRegime",
    "VideoFormat",
    "build_ranked_production_slate",
    "check_catalog_cannibalization",
    "score_topic_opportunity",
    "verify_topic_slate_receipt",
]
