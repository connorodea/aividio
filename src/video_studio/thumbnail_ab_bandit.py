"""Retention-guarded Bayesian Beta-Binomial title & thumbnail A/B/n bandit.

Pure Python 3.13 standard library (`math`, `random`, `sqlite3`, `hmac`, `hashlib`,
`json`, `os`) + Pydantic v2 models with zero external numeric or ML dependencies:

1. ``ArmMetrics`` & ``compute_arm_posterior_summary``: validates ``2..8`` candidate
   arms (safe ``arm_id``, HTML-bracket-free ``title <= 100`` chars, SHA-256 thumbnail
   digest, monotonic funnel ``0 <= engaged_views <= clicks <= impressions``, finite
   non-negative watch time), computes raw CTR + Wilson 95% confidence interval,
   ``avg_retention_pct``, conjugate ``Beta(alpha_0 + engaged_views,
   beta_0 + impressions - engaged_views)`` qualified-CTR posterior, watch-time per
   1,000 impressions, and disqualifies high-click/low-retention clickbait variants
   (``clicks >= min_clicks_for_guardrail`` and ``avg_retention_pct < min_retention_floor_pct``).
2. ``evaluate_ab_experiment`` & ``allocate_bandit_traffic``: runs deterministic seeded
   Monte Carlo Beta draws (``random.Random(seed).betavariate``, zero global RNG state
   mutation) over eligible arms to compute empirical ``prob_best`` and
   ``expected_regret`` (``E[max_j theta_j - theta_i]``), enforces ``min_impressions_per_arm``,
   ``win_probability_threshold``, and ``max_expected_regret``, emits ``RUNNING``,
   ``WINNER_DECLARED``, ``INCONCLUSIVE``, or ``ALL_ARMS_DISQUALIFIED``, and converts
   posterior probabilities into exact ``10_000``-bps integer rotation weights with
   ``>= min_explore_bps`` floor on eligible arms and ``0`` bps on disqualified arms.
3. ``ThumbnailBanditStore`` & ``BanditDecisionReceipt``: SQLite WAL store with
   idempotent ``record_observation_batch`` (preventing duplicate YouTube Analytics sync
   counting), HMAC-SHA256 signed decision receipts (``verify_bandit_receipt`` raising
   ``422`` on tamper), ``404`` tenant isolation, and ``O_NOFOLLOW`` symlink guards.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import random
import re
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

__all__ = [
    "ArmDefinition",
    "ArmEvaluation",
    "ArmMetrics",
    "ArmObservationDelta",
    "ArmPosteriorSummary",
    "BanditDecisionReceipt",
    "BatchIngestResult",
    "ExperimentEvaluation",
    "ExperimentStatus",
    "ThumbnailBanditError",
    "ThumbnailBanditNotFoundError",
    "ThumbnailBanditStore",
    "ThumbnailBanditValidationError",
    "allocate_bandit_traffic",
    "compute_arm_posterior_summary",
    "evaluate_ab_experiment",
    "verify_bandit_receipt",
]

ExperimentStatus = Literal[
    "RUNNING",
    "WINNER_DECLARED",
    "INCONCLUSIVE",
    "ALL_ARMS_DISQUALIFIED",
]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WILSON_Z_95 = 1.959963984540054
_TOTAL_BPS = 10_000
_MIN_SIGNING_SECRET_BYTES = 16


class ThumbnailBanditError(Exception):
    """Base error for thumbnail/title A/B bandit operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ThumbnailBanditValidationError(ThumbnailBanditError, ValueError):
    """Raised with HTTP 422 semantics on invalid metrics, parameters, or tampered receipts."""

    status_code: int = 422


class ThumbnailBanditNotFoundError(ThumbnailBanditError, LookupError):
    """Raised with HTTP 404 semantics on missing or cross-tenant experiments/receipts."""

    status_code: int = 404


def _validate_safe_id(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise ThumbnailBanditValidationError(f"Invalid {field_name}: {value!r}")
    return cleaned


def _validate_title(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 100:
        raise ValueError("title must be 1..100 non-whitespace characters.")
    if "<" in cleaned or ">" in cleaned:
        raise ValueError("title must not contain '<' or '>' HTML bracket characters.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("title must not contain control characters.")
    return cleaned


def _validate_sha256(value: str, field_name: str) -> str:
    cleaned = value.strip().lower()
    if not _SHA256_RE.match(cleaned):
        raise ValueError(f"{field_name} must be a 64-character lowercase hex SHA-256 digest.")
    return cleaned


def _validate_signing_secret(secret: str | bytes) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if len(raw) < _MIN_SIGNING_SECRET_BYTES:
        raise ThumbnailBanditValidationError(f"signing_secret must be at least {_MIN_SIGNING_SECRET_BYTES} bytes.")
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
        raise ThumbnailBanditValidationError(f"{label} must not be empty.")
    expanded = raw_path.expanduser()
    probe = expanded if expanded.is_absolute() else Path.cwd() / expanded
    parts = probe.parts
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink() and not _is_macos_private_root_symlink(cur):
            raise ThumbnailBanditValidationError(f"Symlink path rejected for {label}: {cur}")
    return probe


def _wilson_95_interval(successes: int, trials: int) -> tuple[float, float]:
    if trials <= 0:
        return 0.0, 1.0
    z = _WILSON_Z_95
    z2 = z * z
    n = float(trials)
    p = successes / n
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    radicand = max(0.0, (p * (1.0 - p) + z2 / (4.0 * n)) / n)
    half = (z * math.sqrt(radicand)) / denom
    return max(0.0, center - half), min(1.0, center + half)


class ArmDefinition(BaseModel):
    """Initial candidate packaging definition (title + thumbnail SHA-256)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arm_id: str
    title: str
    thumbnail_sha256: str

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ThumbnailBanditValidationError(str(exc)) from exc

    @field_validator("arm_id")
    @classmethod
    def _check_arm_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid arm_id: {value!r}")
        return value.strip()

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        return _validate_title(value)

    @field_validator("thumbnail_sha256")
    @classmethod
    def _check_thumb_sha(cls, value: str) -> str:
        return _validate_sha256(value, "thumbnail_sha256")


class ArmMetrics(BaseModel):
    """Observed impression, click, engaged-view, and watch-time metrics for one variant arm."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arm_id: str
    title: str
    thumbnail_sha256: str
    impressions: int = Field(default=0)
    clicks: int = Field(default=0)
    engaged_views: int = Field(default=0)
    total_watch_time_s: float = Field(default=0.0)
    video_duration_s: float

    def __init__(self, **data: Any) -> None:
        for int_field in ("impressions", "clicks", "engaged_views"):
            if int_field in data and isinstance(data[int_field], bool):
                raise ThumbnailBanditValidationError(f"{int_field} must be an integer, not bool.")
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ThumbnailBanditValidationError(str(exc)) from exc

    @field_validator("arm_id")
    @classmethod
    def _check_arm_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid arm_id: {value!r}")
        return value.strip()

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        return _validate_title(value)

    @field_validator("thumbnail_sha256")
    @classmethod
    def _check_thumb_sha(cls, value: str) -> str:
        return _validate_sha256(value, "thumbnail_sha256")

    @model_validator(mode="after")
    def _check_funnel_invariants(self) -> ArmMetrics:
        if self.impressions < 0:
            raise ValueError("impressions must be >= 0.")
        if self.clicks < 0 or self.clicks > self.impressions:
            raise ValueError("clicks must satisfy 0 <= clicks <= impressions.")
        if self.engaged_views < 0 or self.engaged_views > self.clicks:
            raise ValueError("engaged_views must satisfy 0 <= engaged_views <= clicks.")
        if not math.isfinite(self.video_duration_s) or self.video_duration_s <= 0.0:
            raise ValueError("video_duration_s must be finite and > 0.0.")
        if not math.isfinite(self.total_watch_time_s) or self.total_watch_time_s < 0.0:
            raise ValueError("total_watch_time_s must be finite and >= 0.0.")
        if self.clicks == 0 and self.total_watch_time_s > 0.0:
            raise ValueError("total_watch_time_s must be 0.0 when clicks == 0.")
        max_plausible_wt = self.clicks * self.video_duration_s * 10.0
        if self.clicks > 0 and self.total_watch_time_s > max_plausible_wt:
            raise ValueError("total_watch_time_s exceeds 10x total click duration ceiling.")
        return self


class ArmObservationDelta(BaseModel):
    """Incremental analytics observation delta for a single arm in an ingestion batch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arm_id: str
    impressions_delta: int = Field(default=0)
    clicks_delta: int = Field(default=0)
    engaged_views_delta: int = Field(default=0)
    watch_time_delta_s: float = Field(default=0.0)

    def __init__(self, **data: Any) -> None:
        for int_field in ("impressions_delta", "clicks_delta", "engaged_views_delta"):
            if int_field in data and isinstance(data[int_field], bool):
                raise ThumbnailBanditValidationError(f"{int_field} must be an integer, not bool.")
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise ThumbnailBanditValidationError(str(exc)) from exc

    @model_validator(mode="after")
    def _validate_delta(self) -> ArmObservationDelta:
        if not _SAFE_ID_RE.match(self.arm_id.strip()):
            raise ValueError(f"Invalid arm_id: {self.arm_id!r}")
        if self.impressions_delta < 0 or self.clicks_delta < 0 or self.engaged_views_delta < 0:
            raise ValueError("Observation count deltas must be >= 0.")
        if self.clicks_delta > self.impressions_delta:
            raise ValueError("clicks_delta cannot exceed impressions_delta.")
        if self.engaged_views_delta > self.clicks_delta:
            raise ValueError("engaged_views_delta cannot exceed clicks_delta.")
        if not math.isfinite(self.watch_time_delta_s) or self.watch_time_delta_s < 0.0:
            raise ValueError("watch_time_delta_s must be finite and >= 0.0.")
        return self


class ArmPosteriorSummary(BaseModel):
    """Conjugate Beta posterior, Wilson CI, watch-time yield, and clickbait guardrail state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arm_id: str
    title: str
    thumbnail_sha256: str
    impressions: int
    clicks: int
    engaged_views: int
    raw_ctr: float
    wilson_95_low: float
    wilson_95_high: float
    qualified_ctr: float
    avg_retention_pct: float
    wt_per_1k_impressions_s: float
    posterior_alpha: float
    posterior_beta: float
    posterior_mean: float
    posterior_std: float
    clickbait_disqualified: bool
    disqualification_reason: str | None = None


class ArmEvaluation(BaseModel):
    """Posterior summary augmented with Monte Carlo win probability, expected regret, and bps weight."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arm_id: str
    title: str
    thumbnail_sha256: str
    impressions: int
    clicks: int
    engaged_views: int
    raw_ctr: float
    wilson_95_low: float
    wilson_95_high: float
    qualified_ctr: float
    avg_retention_pct: float
    wt_per_1k_impressions_s: float
    posterior_alpha: float
    posterior_beta: float
    posterior_mean: float
    posterior_std: float
    clickbait_disqualified: bool
    disqualification_reason: str | None = None
    prob_best: float
    expected_regret: float
    traffic_bps: int


class ExperimentEvaluation(BaseModel):
    """Complete A/B/n Bayesian stopping evaluation and 10,000-bps traffic allocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ExperimentStatus
    winner_arm_id: str | None
    recommended_arm_id: str | None
    total_impressions: int
    eligible_arm_count: int
    disqualified_arm_count: int
    seed: int
    draws: int
    arms: list[ArmEvaluation]
    traffic_allocation_bps: dict[str, int]


class BatchIngestResult(BaseModel):
    """Result of idempotent analytics snapshot batch ingestion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    experiment_id: str
    batch_id: str
    deduplicated: bool
    applied_arm_count: int


class BanditDecisionReceipt(BaseModel):
    """HMAC-SHA256 signed receipt of an experiment evaluation and traffic split."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    experiment_id: str
    video_id: str
    status: ExperimentStatus
    winner_arm_id: str | None
    recommended_arm_id: str | None
    total_impressions: int
    seed: int
    draws: int
    traffic_allocation_bps: dict[str, int]
    arms: list[ArmEvaluation]
    created_at: str
    signature_hmac_sha256: str


def compute_arm_posterior_summary(
    arm: ArmMetrics,
    *,
    alpha_0: float = 1.0,
    beta_0: float = 1.0,
    min_clicks_for_guardrail: int = 50,
    min_retention_floor_pct: float = 35.0,
) -> ArmPosteriorSummary:
    """Compute Wilson CI, Beta qualified-CTR posterior, and clickbait disqualification for one arm."""
    if not math.isfinite(alpha_0) or alpha_0 <= 0.0:
        raise ThumbnailBanditValidationError("alpha_0 must be finite and > 0.0.")
    if not math.isfinite(beta_0) or beta_0 <= 0.0:
        raise ThumbnailBanditValidationError("beta_0 must be finite and > 0.0.")
    if min_clicks_for_guardrail < 1:
        raise ThumbnailBanditValidationError("min_clicks_for_guardrail must be >= 1.")
    if not math.isfinite(min_retention_floor_pct) or not (0.0 <= min_retention_floor_pct <= 100.0):
        raise ThumbnailBanditValidationError("min_retention_floor_pct must be within [0.0, 100.0].")

    raw_ctr = arm.clicks / arm.impressions if arm.impressions > 0 else 0.0
    w_low, w_high = _wilson_95_interval(arm.clicks, arm.impressions)
    qual_ctr = arm.engaged_views / arm.impressions if arm.impressions > 0 else 0.0

    avg_retention_pct = (
        (arm.total_watch_time_s / (arm.clicks * arm.video_duration_s)) * 100.0 if arm.clicks > 0 else 0.0
    )
    wt_per_1k = (arm.total_watch_time_s / arm.impressions) * 1000.0 if arm.impressions > 0 else 0.0

    post_alpha = alpha_0 + float(arm.engaged_views)
    post_beta = beta_0 + float(arm.impressions - arm.engaged_views)
    ab_sum = post_alpha + post_beta
    post_mean = post_alpha / ab_sum
    post_var = (post_alpha * post_beta) / ((ab_sum * ab_sum) * (ab_sum + 1.0))
    post_std = math.sqrt(max(0.0, post_var))

    disqualified = (arm.clicks >= min_clicks_for_guardrail) and (avg_retention_pct < min_retention_floor_pct)
    reason = (
        f"Clickbait trap: avg_retention_pct {avg_retention_pct:.2f}% < "
        f"{min_retention_floor_pct:.2f}% floor across {arm.clicks} clicks."
        if disqualified
        else None
    )

    return ArmPosteriorSummary(
        arm_id=arm.arm_id,
        title=arm.title,
        thumbnail_sha256=arm.thumbnail_sha256,
        impressions=arm.impressions,
        clicks=arm.clicks,
        engaged_views=arm.engaged_views,
        raw_ctr=round(raw_ctr, 8),
        wilson_95_low=round(w_low, 8),
        wilson_95_high=round(w_high, 8),
        qualified_ctr=round(qual_ctr, 8),
        avg_retention_pct=round(avg_retention_pct, 6),
        wt_per_1k_impressions_s=round(wt_per_1k, 6),
        posterior_alpha=round(post_alpha, 6),
        posterior_beta=round(post_beta, 6),
        posterior_mean=round(post_mean, 8),
        posterior_std=round(post_std, 8),
        clickbait_disqualified=disqualified,
        disqualification_reason=reason,
    )


def _allocate_bps_from_probs(
    arm_ids: Sequence[str],
    prob_by_id: dict[str, float],
    disqualified_ids: set[str],
    *,
    min_explore_bps: int = 500,
) -> dict[str, int]:
    eligible = [aid for aid in arm_ids if aid not in disqualified_ids]
    if not eligible:
        raise ThumbnailBanditValidationError(
            "Cannot allocate 10,000 bps traffic when all candidate arms are disqualified."
        )
    if min_explore_bps < 0 or min_explore_bps * len(eligible) > _TOTAL_BPS:
        raise ThumbnailBanditValidationError(
            f"min_explore_bps={min_explore_bps} incompatible with {len(eligible)} eligible arms."
        )

    result: dict[str, int] = {aid: 0 for aid in arm_ids}
    if len(eligible) == 1:
        result[eligible[0]] = _TOTAL_BPS
        return result

    active = list(eligible)
    budget = _TOTAL_BPS
    while active:
        total_w = sum(max(0.0, prob_by_id.get(aid, 0.0)) for aid in active)
        if total_w <= 0.0:
            base = budget // len(active)
            rem = budget % len(active)
            for idx, aid in enumerate(active):
                result[aid] = base + (1 if idx < rem else 0)
            break

        shares = {aid: budget * (max(0.0, prob_by_id[aid]) / total_w) for aid in active}
        below = [aid for aid in active if shares[aid] < min_explore_bps]
        if not below:
            floors = {aid: max(min_explore_bps, math.floor(shares[aid])) for aid in active}
            leftover = budget - sum(floors.values())
            ranked = sorted(
                active,
                key=lambda aid: (shares[aid] - floors[aid], prob_by_id[aid], aid),
                reverse=True,
            )
            for idx in range(max(0, leftover)):
                floors[ranked[idx % len(ranked)]] += 1
            for aid, val in floors.items():
                result[aid] = val
            break

        for aid in below:
            result[aid] = min_explore_bps
            budget -= min_explore_bps
        active = [aid for aid in active if aid not in set(below)]

    return result


def allocate_bandit_traffic(
    arms: Sequence[ArmEvaluation],
    *,
    min_explore_bps: int = 500,
) -> dict[str, int]:
    """Convert arm posterior win probabilities into exact 10,000-bps integer rotation weights."""
    if len(arms) < 2 or len(arms) > 8:
        raise ThumbnailBanditValidationError("allocate_bandit_traffic requires 2..8 arms.")
    arm_ids: list[str] = []
    seen: set[str] = set()
    prob_by_id: dict[str, float] = {}
    disqualified: set[str] = set()
    for arm in arms:
        if arm.arm_id in seen:
            raise ThumbnailBanditValidationError(f"Duplicate arm_id: {arm.arm_id!r}")
        seen.add(arm.arm_id)
        if not math.isfinite(arm.prob_best) or arm.prob_best < 0.0:
            raise ThumbnailBanditValidationError(f"Invalid prob_best on {arm.arm_id!r}")
        arm_ids.append(arm.arm_id)
        prob_by_id[arm.arm_id] = arm.prob_best
        if arm.clickbait_disqualified:
            disqualified.add(arm.arm_id)
    return _allocate_bps_from_probs(
        arm_ids,
        prob_by_id,
        disqualified,
        min_explore_bps=min_explore_bps,
    )


def evaluate_ab_experiment(
    arms: Sequence[ArmMetrics],
    *,
    alpha_0: float = 1.0,
    beta_0: float = 1.0,
    min_clicks_for_guardrail: int = 50,
    min_retention_floor_pct: float = 35.0,
    min_impressions_per_arm: int = 500,
    win_probability_threshold: float = 0.95,
    max_expected_regret: float = 0.0015,
    max_impressions_budget: int | None = None,
    min_explore_bps: int = 500,
    draws: int = 10_000,
    seed: int = 42,
) -> ExperimentEvaluation:
    """Evaluate a 2..8 arm Bayesian Beta-Binomial experiment with clickbait protection."""
    if len(arms) < 2 or len(arms) > 8:
        raise ThumbnailBanditValidationError(f"Experiment requires 2..8 arms (got {len(arms)}).")
    if min_impressions_per_arm < 1:
        raise ThumbnailBanditValidationError("min_impressions_per_arm must be >= 1.")
    if not math.isfinite(win_probability_threshold) or not (0.50 <= win_probability_threshold < 1.0):
        raise ThumbnailBanditValidationError("win_probability_threshold must be within [0.50, 1.0).")
    if not math.isfinite(max_expected_regret) or max_expected_regret < 0.0:
        raise ThumbnailBanditValidationError("max_expected_regret must be finite and >= 0.0.")
    if max_impressions_budget is not None and max_impressions_budget < 1:
        raise ThumbnailBanditValidationError("max_impressions_budget must be >= 1 when set.")
    if draws < 500 or draws > 250_000:
        raise ThumbnailBanditValidationError("draws must be within [500, 250000].")

    seen_ids: set[str] = set()
    summaries: list[ArmPosteriorSummary] = []
    for arm in arms:
        if arm.arm_id in seen_ids:
            raise ThumbnailBanditValidationError(f"Duplicate arm_id in experiment: {arm.arm_id!r}")
        seen_ids.add(arm.arm_id)
        summaries.append(
            compute_arm_posterior_summary(
                arm,
                alpha_0=alpha_0,
                beta_0=beta_0,
                min_clicks_for_guardrail=min_clicks_for_guardrail,
                min_retention_floor_pct=min_retention_floor_pct,
            )
        )

    total_impressions = sum(s.impressions for s in summaries)
    eligible = [s for s in summaries if not s.clickbait_disqualified]
    disqualified_ids = {s.arm_id for s in summaries if s.clickbait_disqualified}

    if not eligible:
        zero_alloc = {s.arm_id: 0 for s in summaries}
        eval_arms = [
            ArmEvaluation(
                **s.model_dump(),
                prob_best=0.0,
                expected_regret=0.0,
                traffic_bps=0,
            )
            for s in summaries
        ]
        return ExperimentEvaluation(
            status="ALL_ARMS_DISQUALIFIED",
            winner_arm_id=None,
            recommended_arm_id=None,
            total_impressions=total_impressions,
            eligible_arm_count=0,
            disqualified_arm_count=len(summaries),
            seed=seed,
            draws=draws,
            arms=eval_arms,
            traffic_allocation_bps=zero_alloc,
        )

    prob_best_map: dict[str, float] = {s.arm_id: 0.0 for s in summaries}
    regret_map: dict[str, float] = {s.arm_id: 0.0 for s in summaries}

    if len(eligible) == 1:
        lone = eligible[0]
        prob_best_map[lone.arm_id] = 1.0
        regret_map[lone.arm_id] = 0.0
    else:
        rng = random.Random(seed)  # noqa: S311 - deterministic Monte Carlo posterior integration
        m = len(eligible)
        alphas = [s.posterior_alpha for s in eligible]
        betas = [s.posterior_beta for s in eligible]
        win_counts = [0] * m
        regret_sums = [0.0] * m
        sampled = [0.0] * m

        for _ in range(draws):
            best_idx = 0
            best_val = -1.0
            for j in range(m):
                theta = rng.betavariate(alphas[j], betas[j])
                sampled[j] = theta
                if theta > best_val:
                    best_val = theta
                    best_idx = j
            win_counts[best_idx] += 1
            for j in range(m):
                regret_sums[j] += best_val - sampled[j]

        for j, s in enumerate(eligible):
            prob_best_map[s.arm_id] = round(win_counts[j] / draws, 8)
            regret_map[s.arm_id] = round(regret_sums[j] / draws, 8)

    traffic_bps = _allocate_bps_from_probs(
        [s.arm_id for s in summaries],
        prob_best_map,
        disqualified_ids,
        min_explore_bps=min_explore_bps,
    )

    leader = max(
        eligible,
        key=lambda s: (
            prob_best_map[s.arm_id],
            s.posterior_mean,
            s.wt_per_1k_impressions_s,
            s.arm_id,
        ),
    )
    fallback_best_mean = max(
        eligible,
        key=lambda s: (s.posterior_mean, s.wt_per_1k_impressions_s, s.arm_id),
    )

    all_eligible_sampled = all(s.impressions >= min_impressions_per_arm for s in eligible)
    leader_prob = prob_best_map[leader.arm_id]
    leader_regret = regret_map[leader.arm_id]

    status: ExperimentStatus
    winner_id: str | None
    recommended_id: str | None
    if all_eligible_sampled and leader_prob >= win_probability_threshold and leader_regret <= max_expected_regret:
        status = "WINNER_DECLARED"
        winner_id = leader.arm_id
        recommended_id = leader.arm_id
    elif max_impressions_budget is not None and total_impressions >= max_impressions_budget:
        status = "INCONCLUSIVE"
        winner_id = None
        recommended_id = fallback_best_mean.arm_id
    else:
        status = "RUNNING"
        winner_id = None
        recommended_id = leader.arm_id

    eval_arms = [
        ArmEvaluation(
            **s.model_dump(),
            prob_best=prob_best_map[s.arm_id],
            expected_regret=regret_map[s.arm_id],
            traffic_bps=traffic_bps[s.arm_id],
        )
        for s in summaries
    ]

    return ExperimentEvaluation(
        status=status,
        winner_arm_id=winner_id,
        recommended_arm_id=recommended_id,
        total_impressions=total_impressions,
        eligible_arm_count=len(eligible),
        disqualified_arm_count=len(disqualified_ids),
        seed=seed,
        draws=draws,
        arms=eval_arms,
        traffic_allocation_bps=traffic_bps,
    )


def _canonical_receipt_bytes(data: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in data.items() if k != "signature_hmac_sha256"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_receipt_dict(data: dict[str, Any], secret_bytes: bytes) -> str:
    return hmac.new(secret_bytes, _canonical_receipt_bytes(data), hashlib.sha256).hexdigest()


def verify_bandit_receipt(
    receipt: BanditDecisionReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify HMAC-SHA256 signature of a BanditDecisionReceipt; raises 422 on tamper."""
    secret_bytes = _validate_signing_secret(signing_secret)
    expected = _sign_receipt_dict(receipt.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(expected, receipt.signature_hmac_sha256):
        raise ThumbnailBanditValidationError("BanditDecisionReceipt HMAC verification failed.")
    return True


class ThumbnailBanditStore:
    """SQLite WAL store for idempotent A/B observation batches and signed decision receipts."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        self._db_path = _reject_symlink_chain(Path(db_path), label="db_path")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path.exists() and self._db_path.is_symlink():
            raise ThumbnailBanditValidationError(f"Symlink db_path rejected: {self._db_path}")
        self._secret_bytes = _validate_signing_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"ThumbnailBanditStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.exists() and self._db_path.is_symlink():
            raise ThumbnailBanditValidationError(f"Symlink db_path rejected: {self._db_path}")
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
                CREATE TABLE IF NOT EXISTS bandit_experiments (
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    video_duration_s REAL NOT NULL,
                    max_impressions_budget INTEGER,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, experiment_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bandit_arms (
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    arm_order INTEGER NOT NULL,
                    arm_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    thumbnail_sha256 TEXT NOT NULL,
                    impressions INTEGER NOT NULL DEFAULT 0,
                    clicks INTEGER NOT NULL DEFAULT 0,
                    engaged_views INTEGER NOT NULL DEFAULT 0,
                    total_watch_time_s REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (tenant_id, experiment_id, arm_id),
                    FOREIGN KEY (tenant_id, experiment_id)
                        REFERENCES bandit_experiments (tenant_id, experiment_id)
                        ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bandit_observation_batches (
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    applied_arm_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, experiment_id, batch_id),
                    FOREIGN KEY (tenant_id, experiment_id)
                        REFERENCES bandit_experiments (tenant_id, experiment_id)
                        ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bandit_decision_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    winner_arm_id TEXT,
                    recommended_arm_id TEXT,
                    total_impressions INTEGER NOT NULL,
                    seed INTEGER NOT NULL,
                    draws INTEGER NOT NULL,
                    traffic_allocation_json TEXT NOT NULL,
                    arms_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hmac_sha256 TEXT NOT NULL
                )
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

    def create_experiment(
        self,
        *,
        tenant_id: str,
        experiment_id: str,
        video_id: str,
        video_duration_s: float,
        arms: Sequence[ArmDefinition | ArmMetrics],
        max_impressions_budget: int | None = None,
    ) -> None:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_exp = _validate_safe_id(experiment_id, "experiment_id")
        clean_vid = _validate_safe_id(video_id, "video_id")
        if not math.isfinite(video_duration_s) or video_duration_s <= 0.0:
            raise ThumbnailBanditValidationError("video_duration_s must be finite and > 0.0.")
        if max_impressions_budget is not None and max_impressions_budget < 1:
            raise ThumbnailBanditValidationError("max_impressions_budget must be >= 1 when set.")
        if len(arms) < 2 or len(arms) > 8:
            raise ThumbnailBanditValidationError("create_experiment requires 2..8 arms.")

        seen_ids: set[str] = set()
        validated_arms: list[ArmMetrics] = []
        for item in arms:
            if item.arm_id in seen_ids:
                raise ThumbnailBanditValidationError(f"Duplicate arm_id: {item.arm_id!r}")
            seen_ids.add(item.arm_id)
            if isinstance(item, ArmMetrics):
                validated_arms.append(item)
            else:
                validated_arms.append(
                    ArmMetrics(
                        arm_id=item.arm_id,
                        title=item.title,
                        thumbnail_sha256=item.thumbnail_sha256,
                        video_duration_s=video_duration_s,
                    )
                )

        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO bandit_experiments (
                    tenant_id, experiment_id, video_id, video_duration_s,
                    max_impressions_budget, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_tenant, clean_exp, clean_vid, video_duration_s, max_impressions_budget, now_iso),
            )
            for idx, arm in enumerate(validated_arms):
                conn.execute(
                    """
                    INSERT INTO bandit_arms (
                        tenant_id, experiment_id, arm_order, arm_id, title,
                        thumbnail_sha256, impressions, clicks, engaged_views,
                        total_watch_time_s
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_tenant,
                        clean_exp,
                        idx,
                        arm.arm_id,
                        arm.title,
                        arm.thumbnail_sha256,
                        arm.impressions,
                        arm.clicks,
                        arm.engaged_views,
                        arm.total_watch_time_s,
                    ),
                )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise ThumbnailBanditValidationError(
                f"Experiment {clean_exp!r} already exists for tenant {clean_tenant!r}."
            ) from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def record_observation_batch(
        self,
        *,
        tenant_id: str,
        experiment_id: str,
        batch_id: str,
        arm_deltas: Sequence[ArmObservationDelta],
    ) -> BatchIngestResult:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_exp = _validate_safe_id(experiment_id, "experiment_id")
        clean_batch = _validate_safe_id(batch_id, "batch_id")
        if not arm_deltas:
            raise ThumbnailBanditValidationError("arm_deltas must not be empty.")

        seen_delta_arms: set[str] = set()
        canonical_items: list[dict[str, Any]] = []
        for delta in arm_deltas:
            if delta.arm_id in seen_delta_arms:
                raise ThumbnailBanditValidationError(f"Duplicate arm_id in batch: {delta.arm_id!r}")
            seen_delta_arms.add(delta.arm_id)
            canonical_items.append(
                {
                    "arm_id": delta.arm_id,
                    "impressions_delta": delta.impressions_delta,
                    "clicks_delta": delta.clicks_delta,
                    "engaged_views_delta": delta.engaged_views_delta,
                    "watch_time_delta_s": round(delta.watch_time_delta_s, 6),
                }
            )
        canonical_items.sort(key=lambda d: d["arm_id"])
        payload_sha = hashlib.sha256(
            json.dumps(canonical_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            exp_row = conn.execute(
                """
                SELECT video_duration_s FROM bandit_experiments
                WHERE tenant_id = ? AND experiment_id = ?
                """,
                (clean_tenant, clean_exp),
            ).fetchone()
            if exp_row is None:
                conn.execute("ROLLBACK")
                raise ThumbnailBanditNotFoundError(f"Experiment {clean_exp!r} not found for tenant {clean_tenant!r}.")
            video_dur = float(exp_row["video_duration_s"])

            existing_batch = conn.execute(
                """
                SELECT payload_sha256, applied_arm_count FROM bandit_observation_batches
                WHERE tenant_id = ? AND experiment_id = ? AND batch_id = ?
                """,
                (clean_tenant, clean_exp, clean_batch),
            ).fetchone()
            if existing_batch is not None:
                conn.execute("ROLLBACK")
                if str(existing_batch["payload_sha256"]) != payload_sha:
                    raise ThumbnailBanditValidationError(
                        f"Conflicting observation payload for batch_id {clean_batch!r}."
                    )
                return BatchIngestResult(
                    tenant_id=clean_tenant,
                    experiment_id=clean_exp,
                    batch_id=clean_batch,
                    deduplicated=True,
                    applied_arm_count=int(existing_batch["applied_arm_count"]),
                )

            for delta in arm_deltas:
                arm_row = conn.execute(
                    """
                    SELECT title, thumbnail_sha256, impressions, clicks, engaged_views, total_watch_time_s
                    FROM bandit_arms
                    WHERE tenant_id = ? AND experiment_id = ? AND arm_id = ?
                    """,
                    (clean_tenant, clean_exp, delta.arm_id),
                ).fetchone()
                if arm_row is None:
                    conn.execute("ROLLBACK")
                    raise ThumbnailBanditValidationError(
                        f"Unknown arm_id {delta.arm_id!r} in experiment {clean_exp!r}."
                    )
                updated = ArmMetrics(
                    arm_id=delta.arm_id,
                    title=str(arm_row["title"]),
                    thumbnail_sha256=str(arm_row["thumbnail_sha256"]),
                    impressions=int(arm_row["impressions"]) + delta.impressions_delta,
                    clicks=int(arm_row["clicks"]) + delta.clicks_delta,
                    engaged_views=int(arm_row["engaged_views"]) + delta.engaged_views_delta,
                    total_watch_time_s=float(arm_row["total_watch_time_s"]) + delta.watch_time_delta_s,
                    video_duration_s=video_dur,
                )
                conn.execute(
                    """
                    UPDATE bandit_arms
                    SET impressions = ?, clicks = ?, engaged_views = ?, total_watch_time_s = ?
                    WHERE tenant_id = ? AND experiment_id = ? AND arm_id = ?
                    """,
                    (
                        updated.impressions,
                        updated.clicks,
                        updated.engaged_views,
                        updated.total_watch_time_s,
                        clean_tenant,
                        clean_exp,
                        updated.arm_id,
                    ),
                )

            conn.execute(
                """
                INSERT INTO bandit_observation_batches (
                    tenant_id, experiment_id, batch_id, payload_sha256,
                    applied_arm_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_tenant,
                    clean_exp,
                    clean_batch,
                    payload_sha,
                    len(arm_deltas),
                    datetime.now(UTC).isoformat(),
                ),
            )
            conn.execute("COMMIT")
            return BatchIngestResult(
                tenant_id=clean_tenant,
                experiment_id=clean_exp,
                batch_id=clean_batch,
                deduplicated=False,
                applied_arm_count=len(arm_deltas),
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_experiment_arms(self, tenant_id: str, experiment_id: str) -> list[ArmMetrics]:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_exp = _validate_safe_id(experiment_id, "experiment_id")
        conn = self._connect()
        try:
            exp_row = conn.execute(
                """
                SELECT video_duration_s FROM bandit_experiments
                WHERE tenant_id = ? AND experiment_id = ?
                """,
                (clean_tenant, clean_exp),
            ).fetchone()
            if exp_row is None:
                raise ThumbnailBanditNotFoundError(f"Experiment {clean_exp!r} not found for tenant {clean_tenant!r}.")
            video_dur = float(exp_row["video_duration_s"])
            rows = conn.execute(
                """
                SELECT arm_id, title, thumbnail_sha256, impressions, clicks,
                       engaged_views, total_watch_time_s
                FROM bandit_arms
                WHERE tenant_id = ? AND experiment_id = ?
                ORDER BY arm_order ASC
                """,
                (clean_tenant, clean_exp),
            ).fetchall()
        finally:
            conn.close()

        return [
            ArmMetrics(
                arm_id=str(r["arm_id"]),
                title=str(r["title"]),
                thumbnail_sha256=str(r["thumbnail_sha256"]),
                impressions=int(r["impressions"]),
                clicks=int(r["clicks"]),
                engaged_views=int(r["engaged_views"]),
                total_watch_time_s=float(r["total_watch_time_s"]),
                video_duration_s=video_dur,
            )
            for r in rows
        ]

    def evaluate_and_save_receipt(
        self,
        *,
        tenant_id: str,
        experiment_id: str,
        seed: int = 42,
        draws: int = 10_000,
        alpha_0: float = 1.0,
        beta_0: float = 1.0,
        min_clicks_for_guardrail: int = 50,
        min_retention_floor_pct: float = 35.0,
        min_impressions_per_arm: int = 500,
        win_probability_threshold: float = 0.95,
        max_expected_regret: float = 0.0015,
        min_explore_bps: int = 500,
    ) -> BanditDecisionReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_exp = _validate_safe_id(experiment_id, "experiment_id")
        conn = self._connect()
        try:
            exp_row = conn.execute(
                """
                SELECT video_id, max_impressions_budget FROM bandit_experiments
                WHERE tenant_id = ? AND experiment_id = ?
                """,
                (clean_tenant, clean_exp),
            ).fetchone()
        finally:
            conn.close()
        if exp_row is None:
            raise ThumbnailBanditNotFoundError(f"Experiment {clean_exp!r} not found for tenant {clean_tenant!r}.")

        arms = self.get_experiment_arms(clean_tenant, clean_exp)
        budget = int(exp_row["max_impressions_budget"]) if exp_row["max_impressions_budget"] is not None else None
        ev = evaluate_ab_experiment(
            arms,
            alpha_0=alpha_0,
            beta_0=beta_0,
            min_clicks_for_guardrail=min_clicks_for_guardrail,
            min_retention_floor_pct=min_retention_floor_pct,
            min_impressions_per_arm=min_impressions_per_arm,
            win_probability_threshold=win_probability_threshold,
            max_expected_regret=max_expected_regret,
            max_impressions_budget=budget,
            min_explore_bps=min_explore_bps,
            draws=draws,
            seed=seed,
        )

        unsigned: dict[str, Any] = {
            "receipt_id": f"bdr_{uuid.uuid4().hex}",
            "tenant_id": clean_tenant,
            "experiment_id": clean_exp,
            "video_id": str(exp_row["video_id"]),
            "status": ev.status,
            "winner_arm_id": ev.winner_arm_id,
            "recommended_arm_id": ev.recommended_arm_id,
            "total_impressions": ev.total_impressions,
            "seed": ev.seed,
            "draws": ev.draws,
            "traffic_allocation_bps": ev.traffic_allocation_bps,
            "arms": [a.model_dump(mode="json") for a in ev.arms],
            "created_at": datetime.now(UTC).isoformat(),
        }
        sig = _sign_receipt_dict(unsigned, self._secret_bytes)
        receipt = BanditDecisionReceipt(**unsigned, signature_hmac_sha256=sig)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO bandit_decision_receipts (
                    receipt_id, tenant_id, experiment_id, video_id, status,
                    winner_arm_id, recommended_arm_id, total_impressions, seed,
                    draws, traffic_allocation_json, arms_json, created_at,
                    signature_hmac_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.tenant_id,
                    receipt.experiment_id,
                    receipt.video_id,
                    receipt.status,
                    receipt.winner_arm_id,
                    receipt.recommended_arm_id,
                    receipt.total_impressions,
                    receipt.seed,
                    receipt.draws,
                    json.dumps(receipt.traffic_allocation_bps, sort_keys=True, separators=(",", ":")),
                    json.dumps([a.model_dump(mode="json") for a in receipt.arms], separators=(",", ":")),
                    receipt.created_at,
                    receipt.signature_hmac_sha256,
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

    def get_decision_receipt(self, tenant_id: str, receipt_id: str) -> BanditDecisionReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_id = _validate_safe_id(receipt_id, "receipt_id")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM bandit_decision_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (clean_id, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ThumbnailBanditNotFoundError(
                f"BanditDecisionReceipt {clean_id!r} not found for tenant {clean_tenant!r}."
            )
        try:
            rec = BanditDecisionReceipt(
                receipt_id=str(row["receipt_id"]),
                tenant_id=str(row["tenant_id"]),
                experiment_id=str(row["experiment_id"]),
                video_id=str(row["video_id"]),
                status=row["status"],
                winner_arm_id=row["winner_arm_id"],
                recommended_arm_id=row["recommended_arm_id"],
                total_impressions=int(row["total_impressions"]),
                seed=int(row["seed"]),
                draws=int(row["draws"]),
                traffic_allocation_bps=json.loads(str(row["traffic_allocation_json"])),
                arms=[ArmEvaluation(**a) for a in json.loads(str(row["arms_json"]))],
                created_at=str(row["created_at"]),
                signature_hmac_sha256=str(row["signature_hmac_sha256"]),
            )
        except (ValidationError, ValueError, TypeError) as exc:
            raise ThumbnailBanditValidationError(f"Corrupted decision receipt row: {exc}") from exc

        verify_bandit_receipt(rec, signing_secret=self._secret_bytes)
        return rec
