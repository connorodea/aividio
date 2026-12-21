"""Opportunity ranker: comparable outlier score, competition, seasonality, and production suitability (VS-15-008).

Reuses :mod:`video_studio.intel.cohort` (age buckets, channel-scale bands, comparable median & outlier
scoring) and :mod:`video_studio.intel.topic_demand` (stored demand series, trend slope, seasonality)
rather than adding a second scorer. Every persisted format cost envelope and opportunity ranking report
lives strictly inside the caller's tenant intel directory ``<data_dir>/tenants/<tenant_id>/intel/``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from video_studio.intel import cohort, topic_demand
from video_studio.intel.providers import _seed, safe_slug, tenant_intel_dir

ProductionMode = Literal["programmatic", "generative", "hybrid"]
EffortTier = Literal["low", "medium", "high"]
ConfidenceLevel = Literal["low", "medium", "high"]
OpportunityProviderKind = Literal["stored", "offline"]

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ShortLabelStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
RationaleStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

UNRANKED_NO_ENVELOPE = "format declares no cost envelope"
UNRANKED_NO_COMPARABLES = "no comparable videos matching format, age_bucket, and channel_scale"
UNRANKED_ZERO_MEDIAN = "comparable median views is zero"
UNRANKED_MISSING_AUDIENCE = "audience is required for a ranked opportunity record"


def _require_finite(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number")
    return float(value)


def normalize_format_key(format_name: str) -> str:
    """Normalize a format identifier for envelope matching."""
    return format_name.strip().lower()


def compute_input_hash(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over a canonical JSON input payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OpportunityRankingWeights:
    """Caller-configurable weights combining the four ranking dimensions."""

    outlier: float = 0.35
    competition: float = 0.20
    seasonality: float = 0.20
    suitability: float = 0.25

    def __post_init__(self) -> None:
        for name in ("outlier", "competition", "seasonality", "suitability"):
            val = getattr(self, name)
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"weight {name} must be finite and non-negative")
        total = self.outlier + self.competition + self.seasonality + self.suitability
        if total <= 0.0:
            raise ValueError("ranking weights must sum to a positive number")


DEFAULT_RANKING_WEIGHTS = OpportunityRankingWeights()


class FormatCostEnvelope(BaseModel):
    """Declared programmatic and generative cost envelope for one production format."""

    model_config = ConfigDict(extra="forbid")

    format: ShortLabelStr
    programmatic_min_usd: float = Field(ge=0.0)
    programmatic_max_usd: float = Field(ge=0.0)
    generative_min_usd: float = Field(ge=0.0)
    generative_max_usd: float = Field(ge=0.0)
    preferred_mode: ProductionMode | None = None
    max_budget_usd: float | None = Field(default=None, gt=0.0)
    updated_at: datetime | None = None

    @field_validator(
        "programmatic_min_usd",
        "programmatic_max_usd",
        "generative_min_usd",
        "generative_max_usd",
    )
    @classmethod
    def _finite_cost(cls, value: float, info: Any) -> float:
        return _require_finite(value, info.field_name)

    @field_validator("max_budget_usd")
    @classmethod
    def _finite_budget(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _require_finite(value, "max_budget_usd")

    @model_validator(mode="after")
    def _validate_bounds(self) -> FormatCostEnvelope:
        if self.programmatic_max_usd < self.programmatic_min_usd:
            raise ValueError("programmatic_max_usd must be >= programmatic_min_usd")
        if self.generative_max_usd < self.generative_min_usd:
            raise ValueError("generative_max_usd must be >= generative_min_usd")
        return self


class ComparableVideo(BaseModel):
    """Stored comparable video observation matched by format, age bucket, and channel scale."""

    model_config = ConfigDict(extra="forbid")

    video_id: ShortLabelStr
    format: ShortLabelStr
    views: int = Field(ge=0)
    age_days: float | None = Field(default=None, ge=0.0)
    age_bucket: ShortLabelStr | None = None
    channel_subscribers: int | None = Field(default=None, ge=0)
    channel_scale: ShortLabelStr | None = None
    title: str = ""
    channel_id: str | None = None

    @field_validator("age_days")
    @classmethod
    def _finite_age(cls, value: float | None) -> float | None:
        return _require_finite(value, "age_days") if value is not None else None

    @model_validator(mode="after")
    def _require_dimensions(self) -> ComparableVideo:
        if self.age_days is None and self.age_bucket is None:
            raise ValueError("comparable video requires age_days or age_bucket")
        if self.channel_subscribers is None and self.channel_scale is None:
            raise ValueError("comparable video requires channel_subscribers or channel_scale")
        return self


class DemandPoint(BaseModel):
    """One stored bucket in a topic's search-demand time series."""

    model_config = ConfigDict(extra="forbid")

    date: ShortLabelStr
    value: float = Field(ge=0.0)
    partial: bool = False

    @field_validator("value")
    @classmethod
    def _finite_value(cls, value: float) -> float:
        return _require_finite(value, "value")


class OpportunityCandidateInput(BaseModel):
    """Candidate video/topic opportunity submitted for scoring and ranking."""

    model_config = ConfigDict(extra="forbid")

    candidate_id: ShortLabelStr | None = None
    topic: NonEmptyStr
    audience: NonEmptyStr | None = None
    original_angle: NonEmptyStr
    format: ShortLabelStr
    views: int = Field(ge=0)
    age_days: float | None = Field(default=None, ge=0.0)
    age_bucket: ShortLabelStr | None = None
    channel_subscribers: int | None = Field(default=None, ge=0)
    channel_scale: ShortLabelStr | None = None
    production_mode: ProductionMode = "programmatic"
    estimated_programmatic_cost_usd: float | None = Field(default=None, ge=0.0)
    estimated_generative_cost_usd: float | None = Field(default=None, ge=0.0)
    generative_share: float | None = Field(default=None, ge=0.0, le=1.0)
    estimated_hours: float | None = Field(default=None, gt=0.0)
    competing_video_count: int | None = Field(default=None, ge=0)
    demand_series: list[DemandPoint] | None = None
    comparable_videos: list[ComparableVideo] | None = None

    @field_validator(
        "age_days",
        "estimated_programmatic_cost_usd",
        "estimated_generative_cost_usd",
        "generative_share",
        "estimated_hours",
    )
    @classmethod
    def _finite_optional(cls, value: float | None, info: Any) -> float | None:
        return _require_finite(value, info.field_name) if value is not None else None

    @model_validator(mode="after")
    def _require_dimensions(self) -> OpportunityCandidateInput:
        if self.age_days is None and self.age_bucket is None:
            raise ValueError("candidate requires age_days or age_bucket")
        if self.channel_subscribers is None and self.channel_scale is None:
            raise ValueError("candidate requires channel_subscribers or channel_scale")
        return self


class EstimatedEffort(BaseModel):
    """Structured production effort derived from the candidate and its format cost envelope."""

    model_config = ConfigDict(extra="forbid")

    production_mode: ProductionMode
    effort_tier: EffortTier
    estimated_programmatic_cost_usd: float = Field(ge=0.0)
    estimated_generative_cost_usd: float = Field(ge=0.0)
    estimated_total_cost_usd: float = Field(ge=0.0)
    estimated_hours: float | None = Field(default=None, gt=0.0)
    summary: NonEmptyStr


class OpportunityConfidence(BaseModel):
    """Evidence-backed confidence rating with its explicit factual basis."""

    model_config = ConfigDict(extra="forbid")

    score: float = Field(ge=0.0, le=1.0)
    level: ConfidenceLevel
    basis: RationaleStr


class RankedOpportunityRecord(BaseModel):
    """Strict ranked-opportunity schema: every required field must be present and non-empty."""

    model_config = ConfigDict(extra="forbid")

    rank: int = Field(ge=1)
    overall_score: float = Field(ge=0.0)
    topic: NonEmptyStr
    audience: NonEmptyStr
    original_angle: NonEmptyStr
    comparable_evidence_ids: tuple[ShortLabelStr, ...] = Field(min_length=1)
    estimated_effort: EstimatedEffort
    format: ShortLabelStr
    confidence: OpportunityConfidence
    rationale: RationaleStr
    outlier_score: float = Field(ge=0.0)
    comparable_median_views: float = Field(gt=0.0)
    comparable_count: int = Field(ge=1)
    age_bucket: ShortLabelStr
    channel_scale: ShortLabelStr
    competition_score: float = Field(ge=0.0, le=1.0)
    competing_video_count: int = Field(ge=0)
    demand_level: float = Field(ge=0.0)
    seasonality_score: float = Field(ge=0.0, le=1.0)
    seasonality_index: float = Field(ge=0.0)
    production_suitability_score: float = Field(ge=0.0, le=1.0)
    input_hash: ShortLabelStr


class UnrankedOpportunityCandidate(BaseModel):
    """Candidate left unranked (e.g., format declares no cost envelope or lacks comparables)."""

    model_config = ConfigDict(extra="forbid")

    topic: NonEmptyStr
    format: ShortLabelStr
    audience: str | None = None
    original_angle: NonEmptyStr
    reason: RationaleStr
    outlier_score: float | None = None
    comparable_median_views: float | None = None
    comparable_count: int = Field(default=0, ge=0)
    comparable_evidence_ids: tuple[str, ...] = ()
    age_bucket: str | None = None
    channel_scale: str | None = None
    competition_score: float | None = None
    seasonality_score: float | None = None
    production_suitability_score: float | None = None
    input_hash: ShortLabelStr


class OpportunityReport(BaseModel):
    """Tenant-scoped opportunity ranking report containing ranked and unranked candidates."""

    model_config = ConfigDict(extra="forbid")

    id: UUID | None = None
    created_at: datetime | None = None
    generated_at: str
    channel_id: UUID | None = None
    provider: OpportunityProviderKind
    input_hash: ShortLabelStr
    ranked: tuple[RankedOpportunityRecord, ...]
    unranked: tuple[UnrankedOpportunityCandidate, ...]


@runtime_checkable
class OpportunityInputProvider(Protocol):
    """Provider supplying demand series and comparable videos when stored inputs are omitted."""

    name: str

    def get_demand_series(
        self,
        topic: str,
        *,
        input_hash: str,
        geo: str = topic_demand.DEFAULT_GEO,
        timeframe: str = topic_demand.DEFAULT_TIMEFRAME,
    ) -> dict[str, Any]: ...

    def get_comparable_videos(
        self,
        format_name: str,
        age_bucket: str,
        channel_scale: str,
        *,
        input_hash: str,
        count: int = 7,
    ) -> list[ComparableVideo]: ...


class OfflineOpportunityProvider:
    """Deterministic offline provider keyed strictly on SHA-256 input hashes.

    Identical input hashes always yield bit-for-bit identical demand series and comparable videos.
    """

    name = "offline"

    def get_demand_series(
        self,
        topic: str,
        *,
        input_hash: str,
        geo: str = topic_demand.DEFAULT_GEO,
        timeframe: str = topic_demand.DEFAULT_TIMEFRAME,
    ) -> dict[str, Any]:
        h = _seed(f"demand|{input_hash}")
        base_level = 20.0 + float(h % 60)
        seasonal_amp = 4.0 + float((h >> 8) % 24)
        phase = float((h >> 16) % 12)
        drift = float(((h >> 24) % 17) - 8) / 10.0
        series: list[dict[str, Any]] = []
        for idx in range(13):
            wave = seasonal_amp * math.sin(2.0 * math.pi * (idx + phase) / 12.0)
            val = max(1.0, min(100.0, round(base_level + wave + drift * idx, 2)))
            series.append(
                {
                    "date": f"2026-{idx % 12 + 1:02d}-01",
                    "value": val,
                    "partial": idx == 12,
                }
            )
        return {
            "keyword": topic.strip(),
            "geo": geo,
            "timeframe": timeframe,
            "granularity": "monthly",
            "stale": False,
            "series": series,
        }

    def get_comparable_videos(
        self,
        format_name: str,
        age_bucket: str,
        channel_scale: str,
        *,
        input_hash: str,
        count: int = 7,
    ) -> list[ComparableVideo]:
        h = _seed(f"comparables|{input_hash}")
        effective_count = max(3, min(count, 3 + (h % 8)))
        scale_floor = 5_000 + (h % 45_000)
        videos: list[ComparableVideo] = []
        for idx in range(effective_count):
            item_seed = _seed(f"comp|{input_hash}|{idx}")
            views = scale_floor + (item_seed % (scale_floor * 4))
            videos.append(
                ComparableVideo(
                    video_id=f"offline-comp-{item_seed:012x}",
                    format=format_name,
                    views=views,
                    age_bucket=age_bucket,
                    channel_scale=channel_scale,
                    title=f"Comparable {format_name} study {idx + 1}",
                    channel_id=f"offline-ch-{(item_seed >> 8) & 0xFFFFFFFF:08x}",
                )
            )
        return videos


def compute_competition(competing_video_count: int, demand_level: float) -> dict[str, Any]:
    """Compute normalized competition score in ``[0.0, 1.0]`` from stored comparable counts and demand."""
    if competing_video_count < 0:
        raise ValueError("competing_video_count must be non-negative")
    demand = max(0.0, float(demand_level))
    denom = float(competing_video_count) + demand
    score = round(float(competing_video_count) / denom, 4) if denom > 0.0 else 0.0
    ratio = round(float(competing_video_count) / demand, 4) if demand > 0.0 else None
    return {
        "competing_video_count": int(competing_video_count),
        "demand_level": round(demand, 2),
        "competition_ratio": ratio,
        "competition_score": score,
    }


def _axis_fit(cost: float, lo: float, hi: float) -> float:
    if cost <= lo:
        return 1.0
    if cost <= hi:
        return 1.0 - 0.5 * ((cost - lo) / (hi - lo)) if hi > lo else 1.0
    return 0.5 * (hi / cost) if hi > 0.0 and cost > 0.0 else 0.0


def compute_production_suitability(
    candidate: OpportunityCandidateInput,
    envelope: FormatCostEnvelope | None,
) -> tuple[float | None, EstimatedEffort | None]:
    """Score candidate production suitability against its format's declared cost envelope.

    Returns ``(None, None)`` when ``envelope`` is ``None`` so candidates without a declared
    format cost envelope are never defaulted or silently ranked.
    """
    if envelope is None:
        return None, None

    prog_mid = 0.5 * (envelope.programmatic_min_usd + envelope.programmatic_max_usd)
    gen_mid = 0.5 * (envelope.generative_min_usd + envelope.generative_max_usd)

    if candidate.estimated_programmatic_cost_usd is not None or candidate.estimated_generative_cost_usd is not None:
        prog_cost = (
            candidate.estimated_programmatic_cost_usd if candidate.estimated_programmatic_cost_usd is not None else 0.0
        )
        gen_cost = (
            candidate.estimated_generative_cost_usd if candidate.estimated_generative_cost_usd is not None else 0.0
        )
    else:
        default_share = {"programmatic": 0.0, "hybrid": 0.5, "generative": 1.0}[candidate.production_mode]
        share = candidate.generative_share if candidate.generative_share is not None else default_share
        prog_cost = round((1.0 - share) * prog_mid, 4)
        gen_cost = round(share * gen_mid, 4)

    total_cost = round(prog_cost + gen_cost, 4)
    prog_fit = _axis_fit(prog_cost, envelope.programmatic_min_usd, envelope.programmatic_max_usd)
    gen_fit = _axis_fit(gen_cost, envelope.generative_min_usd, envelope.generative_max_usd)

    if candidate.production_mode == "programmatic":
        base_fit = prog_fit if gen_cost == 0.0 else 0.5 * (prog_fit + gen_fit)
    elif candidate.production_mode == "generative":
        base_fit = gen_fit if prog_cost == 0.0 else 0.5 * (prog_fit + gen_fit)
    else:
        if total_cost > 0.0:
            base_fit = (prog_cost * prog_fit + gen_cost * gen_fit) / total_cost
        else:
            base_fit = 0.5 * (prog_fit + gen_fit)

    if envelope.max_budget_usd is not None and total_cost > envelope.max_budget_usd:
        base_fit *= envelope.max_budget_usd / total_cost

    if envelope.preferred_mode is not None and candidate.production_mode != envelope.preferred_mode:
        base_fit *= 0.9

    suitability = round(max(0.0, min(1.0, base_fit)), 4)

    ceiling = max(envelope.programmatic_max_usd, envelope.generative_max_usd, envelope.max_budget_usd or 0.0)
    if ceiling <= 0.0:
        tier: EffortTier = "low" if total_cost == 0.0 else "high"
    else:
        ratio = total_cost / ceiling
        tier = "low" if ratio <= 0.35 else "medium" if ratio <= 0.75 else "high"

    summary = (
        f"{candidate.production_mode} ({tier} effort): "
        f"prog=${prog_cost:.2f} [env ${envelope.programmatic_min_usd:.2f}-${envelope.programmatic_max_usd:.2f}], "
        f"gen=${gen_cost:.2f} [env ${envelope.generative_min_usd:.2f}-${envelope.generative_max_usd:.2f}]"
    )
    effort = EstimatedEffort(
        production_mode=candidate.production_mode,
        effort_tier=tier,
        estimated_programmatic_cost_usd=round(prog_cost, 2),
        estimated_generative_cost_usd=round(gen_cost, 2),
        estimated_total_cost_usd=round(total_cost, 2),
        estimated_hours=candidate.estimated_hours,
        summary=summary,
    )
    return suitability, effort


def _candidate_input_hash(
    candidate: OpportunityCandidateInput,
    comparable_pool: Sequence[ComparableVideo],
    envelope: FormatCostEnvelope | None,
    *,
    resolved_audience: str | None,
) -> str:
    payload: dict[str, Any] = {
        "candidate": candidate.model_dump(mode="json", exclude={"comparable_videos"}),
        "resolved_audience": resolved_audience,
        "comparables": sorted(
            (v.model_dump(mode="json") for v in comparable_pool),
            key=lambda item: (item["video_id"], item["format"]),
        ),
        "envelope": envelope.model_dump(mode="json", exclude={"updated_at"}) if envelope is not None else None,
    }
    return compute_input_hash(payload)


def _compute_confidence(
    *,
    comparable_count: int,
    demand_buckets: int,
    format_name: str,
    age_bucket_label: str,
    channel_scale_label: str,
    provider_kind: OpportunityProviderKind,
) -> OpportunityConfidence:
    comp_factor = comparable_count / (comparable_count + 5.0) if comparable_count > 0 else 0.0
    demand_factor = demand_buckets / (demand_buckets + 6.0) if demand_buckets > 0 else 0.0
    score = round(0.6 * comp_factor + 0.4 * demand_factor, 4)
    level: ConfidenceLevel = "high" if score >= 0.7 else "medium" if score >= 0.4 else "low"
    basis = (
        f"n={comparable_count} comparable videos "
        f"(format={format_name}, age_bucket={age_bucket_label}, channel_scale={channel_scale_label}); "
        f"demand_buckets={demand_buckets}; declared format cost envelope matched; source={provider_kind}"
    )
    return OpportunityConfidence(score=score, level=level, basis=basis)


def rank_opportunities(
    candidates: Sequence[OpportunityCandidateInput],
    *,
    format_envelopes: Mapping[str, FormatCostEnvelope] | Sequence[FormatCostEnvelope] = (),
    comparable_videos: Sequence[ComparableVideo] = (),
    default_audience: str | None = None,
    provider: OpportunityInputProvider | None = None,
    weights: OpportunityRankingWeights = DEFAULT_RANKING_WEIGHTS,
    demand_config: topic_demand.DemandConfig = topic_demand.DEFAULT_DEMAND_CONFIG,
    age_buckets: Sequence[tuple[str, float, float]] = cohort.DEFAULT_AGE_BUCKETS,
    scale_bands: Sequence[tuple[str, float, float]] = cohort.DEFAULT_CHANNEL_SCALE_BANDS,
    channel_id: UUID | None = None,
    now: datetime | None = None,
) -> OpportunityReport:
    """Score and rank candidate video opportunities from stored inputs (or deterministic offline provider).

    - Outlier score = ``views / median(comparable views)`` matched on ``(format, age_bucket, channel_scale)``.
    - Competition and seasonality are computed from stored demand series and comparable-video counts.
    - Production suitability scores each candidate against its format's declared cost envelope; any
      candidate whose format declares no envelope is left unranked, never defaulted.
    """
    if isinstance(format_envelopes, Mapping):
        envelope_map = {normalize_format_key(k): v for k, v in format_envelopes.items()}
    else:
        envelope_map = {normalize_format_key(env.format): env for env in format_envelopes}

    provider_kind: OpportunityProviderKind = "offline" if provider is not None else "stored"
    weight_sum = weights.outlier + weights.competition + weights.seasonality + weights.suitability
    clock = now if now is not None else datetime.now(UTC)

    provisional: list[dict[str, Any]] = []
    unranked: list[UnrankedOpportunityCandidate] = []
    candidate_hashes: list[str] = []

    for candidate in candidates:
        resolved_audience = candidate.audience or (default_audience.strip() if default_audience else None)
        envelope = envelope_map.get(normalize_format_key(candidate.format))
        merged_pool: list[ComparableVideo] = list(comparable_videos)
        if candidate.comparable_videos:
            merged_pool.extend(candidate.comparable_videos)

        resolved_age = (
            candidate.age_bucket
            if candidate.age_bucket is not None
            else cohort.age_bucket(float(candidate.age_days or 0.0), age_buckets=age_buckets)
        )
        resolved_scale = (
            candidate.channel_scale.strip().lower()
            if candidate.channel_scale is not None
            else cohort.channel_scale_bucket(int(candidate.channel_subscribers or 0), scale_bands=scale_bands)
        )

        cand_hash = _candidate_input_hash(candidate, merged_pool, envelope, resolved_audience=resolved_audience)
        candidate_hashes.append(cand_hash)

        if not merged_pool and provider is not None:
            merged_pool = provider.get_comparable_videos(
                candidate.format,
                resolved_age,
                resolved_scale,
                input_hash=cand_hash,
            )

        outlier_stats = cohort.comparable_outlier_stats(
            candidate.views,
            format_name=candidate.format,
            comparable_videos=[v.model_dump() for v in merged_pool],
            age_days=candidate.age_days,
            age_bucket_label=resolved_age,
            channel_subscribers=candidate.channel_subscribers,
            channel_scale_label=resolved_scale,
            exclude_video_id=candidate.candidate_id,
            age_buckets=age_buckets,
            scale_bands=scale_bands,
        )

        if candidate.demand_series is not None:
            demand_item: Mapping[str, Any] = {"series": [pt.model_dump() for pt in candidate.demand_series]}
        elif provider is not None:
            demand_item = provider.get_demand_series(candidate.topic, input_hash=cand_hash)
        else:
            demand_item = {"series": []}

        seas = topic_demand.seasonality_metrics(demand_item, config=demand_config)
        competing_count = (
            candidate.competing_video_count
            if candidate.competing_video_count is not None
            else int(outlier_stats["comparable_count"])
        )
        comp = compute_competition(competing_count, seas["demand"])
        suitability, effort = compute_production_suitability(candidate, envelope)

        unranked_reason: str | None = None
        if envelope is None or suitability is None or effort is None:
            unranked_reason = UNRANKED_NO_ENVELOPE
        elif outlier_stats["comparable_count"] == 0 or not outlier_stats["comparable_video_ids"]:
            unranked_reason = UNRANKED_NO_COMPARABLES
        elif outlier_stats["outlier_score"] is None or not outlier_stats["comparable_median_views"]:
            unranked_reason = UNRANKED_ZERO_MEDIAN
        elif not resolved_audience:
            unranked_reason = UNRANKED_MISSING_AUDIENCE

        if unranked_reason is not None:
            unranked.append(
                UnrankedOpportunityCandidate(
                    topic=candidate.topic,
                    format=candidate.format,
                    audience=resolved_audience,
                    original_angle=candidate.original_angle,
                    reason=unranked_reason,
                    outlier_score=outlier_stats["outlier_score"],
                    comparable_median_views=outlier_stats["comparable_median_views"],
                    comparable_count=int(outlier_stats["comparable_count"]),
                    comparable_evidence_ids=tuple(outlier_stats["comparable_video_ids"]),
                    age_bucket=outlier_stats["age_bucket"],
                    channel_scale=outlier_stats["channel_scale"],
                    competition_score=comp["competition_score"],
                    seasonality_score=seas["seasonality_score"],
                    production_suitability_score=suitability,
                    input_hash=cand_hash,
                )
            )
            continue

        assert resolved_audience is not None
        assert suitability is not None and effort is not None
        outlier_val = float(outlier_stats["outlier_score"])
        outlier_norm = outlier_val / (1.0 + outlier_val)
        competition_headroom = 1.0 - float(comp["competition_score"])
        overall = round(
            100.0
            * (
                weights.outlier * outlier_norm
                + weights.competition * competition_headroom
                + weights.seasonality * float(seas["seasonality_score"])
                + weights.suitability * suitability
            )
            / weight_sum,
            2,
        )
        confidence = _compute_confidence(
            comparable_count=int(outlier_stats["comparable_count"]),
            demand_buckets=int(seas["buckets"]),
            format_name=candidate.format,
            age_bucket_label=outlier_stats["age_bucket"],
            channel_scale_label=outlier_stats["channel_scale"],
            provider_kind=provider_kind,
        )
        rationale = (
            f"Outlier {outlier_val:.2f}x against {outlier_stats['comparable_count']} comparable videos "
            f"(median {outlier_stats['comparable_median_views']:,.0f} views, {outlier_stats['age_bucket']}, "
            f"{outlier_stats['channel_scale']}); competition={comp['competition_score']:.2f} "
            f"(count={comp['competing_video_count']}, demand={seas['demand']:.1f}); "
            f"seasonality={seas['seasonality_score']:.2f} (index={seas['seasonality_index']:.2f}); "
            f"suitability={suitability:.2f} ({effort.production_mode}, ${effort.estimated_total_cost_usd:.2f})."
        )
        provisional.append(
            {
                "overall_score": overall,
                "topic": candidate.topic,
                "audience": resolved_audience,
                "original_angle": candidate.original_angle,
                "comparable_evidence_ids": tuple(outlier_stats["comparable_video_ids"]),
                "estimated_effort": effort,
                "format": candidate.format,
                "confidence": confidence,
                "rationale": rationale,
                "outlier_score": outlier_val,
                "comparable_median_views": float(outlier_stats["comparable_median_views"]),
                "comparable_count": int(outlier_stats["comparable_count"]),
                "age_bucket": outlier_stats["age_bucket"],
                "channel_scale": outlier_stats["channel_scale"],
                "competition_score": float(comp["competition_score"]),
                "competing_video_count": int(comp["competing_video_count"]),
                "demand_level": float(seas["demand"]),
                "seasonality_score": float(seas["seasonality_score"]),
                "seasonality_index": float(seas["seasonality_index"]),
                "production_suitability_score": suitability,
                "input_hash": cand_hash,
            }
        )

    provisional.sort(key=lambda item: (-item["overall_score"], -item["outlier_score"], item["topic"].lower()))
    ranked_records = tuple(RankedOpportunityRecord(rank=idx, **item) for idx, item in enumerate(provisional, start=1))
    report_hash = compute_input_hash(
        {
            "provider": provider_kind,
            "channel_id": str(channel_id) if channel_id is not None else None,
            "candidate_hashes": candidate_hashes,
        }
    )
    return OpportunityReport(
        generated_at=clock.isoformat(),
        channel_id=channel_id,
        provider=provider_kind,
        input_hash=report_hash,
        ranked=ranked_records,
        unranked=tuple(unranked),
    )


# ---------------------------------------------------------------------------
# Tenant-scoped persistence (format cost envelopes & opportunity reports)
# ---------------------------------------------------------------------------


def _tenant_root(data_dir: Path, tenant_id: UUID) -> Path:
    return Path(data_dir).resolve() / "tenants" / str(UUID(str(tenant_id))) / "intel"


def _envelope_path(data_dir: Path, tenant_id: UUID, format_name: str) -> Path:
    slug = safe_slug(normalize_format_key(format_name), fallback="")
    if not slug:
        raise ValueError("format name must contain alphanumeric characters")
    path = tenant_intel_dir(data_dir, tenant_id, "format_envelopes") / f"{slug}.json"
    if not path.resolve().is_relative_to(_tenant_root(data_dir, tenant_id)):
        raise ValueError("resolved format envelope path escapes tenant intel directory")
    return path


def save_format_envelope(data_dir: Path, tenant_id: UUID, envelope: FormatCostEnvelope) -> Path:
    """Atomically store a tenant-scoped format cost envelope."""
    path = _envelope_path(data_dir, tenant_id, envelope.format)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as stream:
        stream.write(envelope.model_dump_json(indent=2))
        stream.close()
        Path(stream.name).replace(path)
    return path


def load_format_envelope(data_dir: Path, tenant_id: UUID, format_name: str) -> FormatCostEnvelope | None:
    """Load one tenant's declared format cost envelope, returning None when absent or invalid."""
    path = _envelope_path(data_dir, tenant_id, format_name)
    try:
        return FormatCostEnvelope.model_validate_json(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None


def load_all_format_envelopes(data_dir: Path, tenant_id: UUID) -> dict[str, FormatCostEnvelope]:
    """Load all declared format cost envelopes belonging strictly to ``tenant_id``."""
    root = tenant_intel_dir(data_dir, tenant_id, "format_envelopes")
    if not root.exists():
        return {}
    envelopes: dict[str, FormatCostEnvelope] = {}
    for path in sorted(root.glob("*.json")):
        try:
            env = FormatCostEnvelope.model_validate_json(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        envelopes[normalize_format_key(env.format)] = env
    return envelopes


def delete_format_envelope(data_dir: Path, tenant_id: UUID, format_name: str) -> bool:
    """Delete a tenant's format cost envelope. Returns True if it existed."""
    path = _envelope_path(data_dir, tenant_id, format_name)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def _opportunity_report_path(data_dir: Path, tenant_id: UUID, slug: str) -> Path:
    path = tenant_intel_dir(data_dir, tenant_id, "opportunities", slug) / "opportunities.json"
    if not path.resolve().is_relative_to(_tenant_root(data_dir, tenant_id)):
        raise ValueError("resolved opportunity report path escapes tenant intel directory")
    return path


def save_opportunity_report(data_dir: Path, tenant_id: UUID, slug: str, report: OpportunityReport) -> Path:
    """Atomically store a tenant-scoped opportunity ranking report."""
    path = _opportunity_report_path(data_dir, tenant_id, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as stream:
        stream.write(report.model_dump_json(indent=2))
        stream.close()
        Path(stream.name).replace(path)
    return path


def load_opportunity_report(data_dir: Path, tenant_id: UUID, slug: str) -> OpportunityReport | None:
    """Read only the requested tenant's opportunity report, returning None if absent or invalid."""
    path = _opportunity_report_path(data_dir, tenant_id, slug)
    try:
        return OpportunityReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None


def delete_opportunity_report(data_dir: Path, tenant_id: UUID, slug: str) -> bool:
    """Delete a tenant-scoped opportunity report if present."""
    path = _opportunity_report_path(data_dir, tenant_id, slug)
    existed = path.exists()
    path.unlink(missing_ok=True)
    with suppress(OSError):
        path.parent.rmdir()
    return existed
