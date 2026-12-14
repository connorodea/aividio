"""Intel slice: trend/topic research, YouTube outliers, reference profiles, format profiles, and quota via REST."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

import strawberry

from video_studio import format_service, intel_api, intel_service, reference_service
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class TopicSource:
    provider: str
    license_type: str
    query: str
    video_id: str
    video_url: str
    title: str
    channel_id: str
    channel_title: str
    published_at: str
    views: int
    duration_s: float
    is_short: bool
    outlier_score: float | None
    views_per_sub: float | None

    @classmethod
    def of(cls, out: Any) -> TopicSource:
        return from_rest(cls, out)


@strawberry.type
class TopicSuggestion:
    topic: str
    angle: str
    score: float
    source: TopicSource

    @classmethod
    def of(cls, out: Any) -> TopicSuggestion:
        return from_rest(cls, out, source=TopicSource.of(out.source))


@strawberry.type
class TrendReportSummary:
    id: uuid.UUID
    created_at: datetime
    source_provider: str
    source_license: str
    queries: list[str]
    channel_id: uuid.UUID | None
    suggestion_count: int
    quota_units_used: int

    @classmethod
    def of(cls, out: intel_service.TrendReportSummary) -> TrendReportSummary:
        return from_rest(cls, out, queries=list(out.queries))


@strawberry.type
class TrendReport:
    id: uuid.UUID
    created_at: datetime
    generated_at: str
    source_provider: str
    source_license: str
    queries: list[str]
    channel_id: uuid.UUID | None
    suggestions: list[TopicSuggestion]
    quota_units_used: int

    @classmethod
    def of(cls, out: intel_api.TrendReportOut) -> TrendReport:
        return from_rest(
            cls,
            out,
            queries=list(out.queries),
            suggestions=[TopicSuggestion.of(item) for item in out.suggestions],
        )


@strawberry.type
class OutlierCandidate:
    video_id: str
    title: str
    channel_id: str
    channel_title: str
    views: int
    duration_s: float
    published_at: str
    query: str
    is_short: bool
    channel_subscribers: int | None
    channel_median_views: float | None
    outlier_score: float | None
    views_per_sub: float | None

    @classmethod
    def of(cls, out: Any) -> OutlierCandidate:
        return from_rest(cls, out)


@strawberry.type
class OutlierReportSummary:
    id: uuid.UUID
    created_at: datetime
    queries: list[str]
    candidate_count: int
    quota_units_used: int

    @classmethod
    def of(cls, out: intel_service.ReportSummary) -> OutlierReportSummary:
        return from_rest(cls, out, queries=list(out.queries))


@strawberry.type
class OutlierReport:
    id: uuid.UUID
    created_at: datetime
    generated_at: str
    queries: list[str]
    candidates: list[OutlierCandidate]
    quota_units_used: int

    @classmethod
    def of(cls, out: intel_api.OutlierReportOut) -> OutlierReport:
        return from_rest(
            cls,
            out,
            queries=list(out.queries),
            candidates=[OutlierCandidate.of(item) for item in out.candidates],
        )


@strawberry.type
class VideoChapter:
    start_s: int
    title: str

    @classmethod
    def of(cls, out: intel_service.Chapter) -> VideoChapter:
        return from_rest(cls, out)


@strawberry.type
class ReferenceMetadata:
    video_id: str
    title: str
    channel_id: str
    channel_title: str
    duration_s: float
    views: int | None
    likes: int | None
    comments: int | None
    published_at: str
    tags: list[str]
    category_id: str | None
    chapters: list[VideoChapter]
    channel_subscribers: int | None
    channel_video_count: int | None
    quota_units_used: int

    @classmethod
    def of(cls, out: intel_service.ReferenceMetadata) -> ReferenceMetadata:
        return from_rest(
            cls,
            out,
            tags=list(out.tags),
            chapters=[VideoChapter.of(ch) for ch in out.chapters],
        )


@strawberry.type
class ResearchQuota:
    utc_day: date
    key_source: str | None
    units_used: int
    units_reserved: int
    units_left: int | None
    daily_limit: int | None

    @classmethod
    def of(cls, out: intel_service.ResearchQuota) -> ResearchQuota:
        return from_rest(cls, out)


@strawberry.type
class ShotLengthDistribution:
    median: float
    mean: float
    p10: float
    p90: float
    count: int

    @classmethod
    def of(cls, out: Any) -> ShotLengthDistribution:
        return from_rest(cls, out)


@strawberry.type
class FormatCostEnvelope:
    format: str
    programmatic_min_usd: float
    programmatic_max_usd: float
    generative_min_usd: float
    generative_max_usd: float
    preferred_mode: str | None
    max_budget_usd: float | None
    updated_at: datetime | None

    @classmethod
    def of(cls, out: Any) -> FormatCostEnvelope:
        return from_rest(cls, out)


@strawberry.type
class ReferenceProfileData:
    duration_s: float
    width: int
    height: int
    fps: float
    word_count: int | None
    wpm: float | None
    chapter_count: int | None
    chapter_lengths_s: list[float] | None
    cut_times_s: list[float]
    cuts_per_min: float
    shot_lengths: ShotLengthDistribution
    scene_threshold: float
    provenance: str | None

    @classmethod
    def of(cls, out: Any) -> ReferenceProfileData:
        return from_rest(
            cls,
            out,
            chapter_lengths_s=list(out.chapter_lengths_s) if out.chapter_lengths_s is not None else None,
            cut_times_s=list(out.cut_times_s),
            shot_lengths=ShotLengthDistribution.of(out.shot_lengths),
        )


@strawberry.type
class ReferenceProfile:
    id: uuid.UUID
    provenance: str
    profile: ReferenceProfileData

    @classmethod
    def of(cls, out: reference_service.ReferenceProfileOut) -> ReferenceProfile:
        return from_rest(cls, out, profile=ReferenceProfileData.of(out.profile))


@strawberry.type
class ReferenceProfileJob:
    id: uuid.UUID
    topic: str
    kind: str
    source_upload_id: uuid.UUID | None
    status: str
    stage: str | None
    progress: float
    error: str | None
    created_at: datetime

    @classmethod
    def of(cls, out: Any) -> ReferenceProfileJob:
        return from_rest(cls, out, status=out.status.value)


@strawberry.type
class ReferenceProfileSummary:
    id: uuid.UUID
    created_at: datetime
    media_ms: int
    wpm: float | None
    cuts_per_min: float

    @classmethod
    def of(cls, out: reference_service.ProfileSummary) -> ReferenceProfileSummary:
        return from_rest(cls, out)


@strawberry.type
class EstimatedEffort:
    production_mode: str
    effort_tier: str
    estimated_programmatic_cost_usd: float
    estimated_generative_cost_usd: float
    estimated_total_cost_usd: float
    estimated_hours: float | None
    summary: str

    @classmethod
    def of(cls, out: Any) -> EstimatedEffort:
        return from_rest(cls, out)


@strawberry.type
class SectionBeat:
    beat: str
    runtime_pct: float

    @classmethod
    def of(cls, out: Any) -> SectionBeat:
        return from_rest(cls, out)


@strawberry.type
class VisualRecipe:
    palette_hexes: list[str]
    character_description: str | None
    scene_types: list[str]
    on_screen_text_density: str | None

    @classmethod
    def of(cls, out: Any) -> VisualRecipe:
        return from_rest(
            cls,
            out,
            palette_hexes=list(out.palette_hexes),
            scene_types=list(out.scene_types),
        )


@strawberry.type
class FormatProfileData:
    hook_pattern: str
    section_beats: list[SectionBeat]
    retention_devices: list[str]
    tone_voice_notes: str
    cta: str | None
    wpm_target: float | None
    visual_recipe: VisualRecipe

    @classmethod
    def of(cls, out: Any) -> FormatProfileData:
        return from_rest(
            cls,
            out,
            section_beats=[SectionBeat.of(item) for item in out.section_beats],
            retention_devices=list(out.retention_devices),
            visual_recipe=VisualRecipe.of(out.visual_recipe),
        )


@strawberry.type
class FormatProfile:
    id: uuid.UUID
    reference_profile_id: uuid.UUID | None
    created_at: datetime
    profile: FormatProfileData
    provenance: str

    @classmethod
    def of(cls, out: format_service.FormatOut) -> FormatProfile:
        return from_rest(cls, out, profile=FormatProfileData.of(out.profile))


@strawberry.type
class FormatProfileSummary:
    id: uuid.UUID
    reference_profile_id: uuid.UUID | None
    created_at: datetime
    hook_pattern: str

    @classmethod
    def of(cls, out: format_service.FormatSummary) -> FormatProfileSummary:
        return from_rest(cls, out)


@strawberry.type
class TopicMeasurement:
    topic: str
    demand: float
    slope: float
    buckets: int
    granularity: str | None
    stale: bool

    @classmethod
    def of(cls, out: intel_service.TopicMeasurement) -> TopicMeasurement:
        return from_rest(cls, out)


@strawberry.type
class NicheCandidate:
    topic: str
    score: float

    @classmethod
    def of(cls, out: intel_service.NicheCandidate) -> NicheCandidate:
        return from_rest(cls, out)


@strawberry.type
class OpportunityConfidence:
    score: float
    level: str
    basis: str

    @classmethod
    def of(cls, out: Any) -> OpportunityConfidence:
        return from_rest(cls, out)


@strawberry.type
class RankedOpportunity:
    rank: int
    overall_score: float
    topic: str
    audience: str
    original_angle: str
    comparable_evidence_ids: list[str]
    estimated_effort: EstimatedEffort
    format: str
    confidence: OpportunityConfidence
    rationale: str
    outlier_score: float
    comparable_median_views: float
    comparable_count: int
    age_bucket: str
    channel_scale: str
    competition_score: float
    competing_video_count: int
    demand_level: float
    seasonality_score: float
    seasonality_index: float
    production_suitability_score: float
    input_hash: str

    @classmethod
    def of(cls, out: Any) -> RankedOpportunity:
        return from_rest(
            cls,
            out,
            comparable_evidence_ids=list(out.comparable_evidence_ids),
            estimated_effort=EstimatedEffort.of(out.estimated_effort),
            confidence=OpportunityConfidence.of(out.confidence),
        )


@strawberry.type
class UnrankedOpportunity:
    topic: str
    format: str
    audience: str | None
    original_angle: str
    reason: str
    outlier_score: float | None
    comparable_median_views: float | None
    comparable_count: int
    comparable_evidence_ids: list[str]
    age_bucket: str | None
    channel_scale: str | None
    competition_score: float | None
    seasonality_score: float | None
    production_suitability_score: float | None
    input_hash: str

    @classmethod
    def of(cls, out: Any) -> UnrankedOpportunity:
        return from_rest(cls, out, comparable_evidence_ids=list(out.comparable_evidence_ids))


@strawberry.type
class OpportunityReportSummary:
    id: uuid.UUID
    created_at: datetime
    channel_id: uuid.UUID | None
    provider: str
    input_hash: str
    ranked_count: int
    unranked_count: int

    @classmethod
    def of(cls, out: intel_service.OpportunityReportSummary) -> OpportunityReportSummary:
        return from_rest(cls, out)


@strawberry.type
class OpportunityReport:
    id: uuid.UUID
    created_at: datetime
    generated_at: str
    channel_id: uuid.UUID | None
    provider: str
    input_hash: str
    ranked: list[RankedOpportunity]
    unranked: list[UnrankedOpportunity]

    @classmethod
    def of(cls, out: intel_api.OpportunityReportOut) -> OpportunityReport:
        return from_rest(
            cls,
            out,
            ranked=[RankedOpportunity.of(item) for item in out.ranked],
            unranked=[UnrankedOpportunity.of(item) for item in out.unranked],
        )


@strawberry.input
class FormatCostEnvelopeInput:
    format: str
    programmatic_min_usd: float
    programmatic_max_usd: float
    generative_min_usd: float
    generative_max_usd: float
    preferred_mode: str | None = None
    max_budget_usd: float | None = None


@strawberry.input
class ComparableVideoInput:
    video_id: str
    format: str
    views: int
    age_days: float | None = None
    age_bucket: str | None = None
    channel_subscribers: int | None = None
    channel_scale: str | None = None
    title: str = ""
    channel_id: str | None = None


@strawberry.input
class DemandPointInput:
    date: str
    value: float
    partial: bool = False


@strawberry.input
class OpportunityCandidateInput:
    topic: str
    original_angle: str
    format: str
    views: int
    candidate_id: str | None = None
    audience: str | None = None
    age_days: float | None = None
    age_bucket: str | None = None
    channel_subscribers: int | None = None
    channel_scale: str | None = None
    production_mode: str = "programmatic"
    estimated_programmatic_cost_usd: float | None = None
    estimated_generative_cost_usd: float | None = None
    generative_share: float | None = None
    estimated_hours: float | None = None
    competing_video_count: int | None = None
    demand_series: list[DemandPointInput] | None = None
    comparable_videos: list[ComparableVideoInput] | None = None


def _input_dict(obj: Any) -> Any:
    if obj is None:
        return None
    if isinstance(obj, list):
        return [_input_dict(item) for item in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _input_dict(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj


@strawberry.type
class IntelQuery:
    @strawberry.field
    def trend_reports(self, info: Info) -> list[TrendReportSummary]:
        return [TrendReportSummary.of(item) for item in rest(intel_api.list_trend_reports, info.context.tenant_id)]

    @strawberry.field
    def trend_report(self, info: Info, id: uuid.UUID) -> TrendReport:
        return TrendReport.of(rest(intel_api.get_trend_report, id, info.context.tenant_id))

    @strawberry.field
    def outlier_reports(self, info: Info) -> list[OutlierReportSummary]:
        return [OutlierReportSummary.of(item) for item in rest(intel_api.list_outlier_reports, info.context.tenant_id)]

    @strawberry.field
    def outlier_report(self, info: Info, id: uuid.UUID) -> OutlierReport:
        return OutlierReport.of(rest(intel_api.get_outlier_report, id, info.context.tenant_id))

    @strawberry.field
    def reference_video(self, info: Info, url: str) -> ReferenceMetadata:
        try:
            video_id = intel_service.parse_video_id(url)
        except ValueError as exc:
            raise ArgumentError(str(exc)) from None
        return ReferenceMetadata.of(
            rest(intel_api.inspect_reference_video, video_id, info.context.tenant_id, info.context.db)
        )

    @strawberry.field
    def research_quota(self, info: Info) -> ResearchQuota:
        return ResearchQuota.of(rest(intel_api.get_research_quota, info.context.tenant_id, info.context.db))

    @strawberry.field
    def reference_profiles(self, info: Info, limit: int = 20) -> list[ReferenceProfileSummary]:
        if not 1 <= limit <= 50:
            raise ArgumentError("limit must be between 1 and 50")
        return [
            ReferenceProfileSummary.of(item)
            for item in rest(intel_api.list_reference_profiles, info.context.tenant_id, info.context.db, limit)
        ]

    @strawberry.field
    def reference_profile(self, info: Info, id: uuid.UUID) -> ReferenceProfile:
        return ReferenceProfile.of(rest(intel_api.get_reference_profile, id, info.context.tenant_id, info.context.db))

    @strawberry.field
    def format_profiles(self, info: Info, limit: int = 20) -> list[FormatProfileSummary]:
        if not 1 <= limit <= 50:
            raise ArgumentError("limit must be between 1 and 50")
        return [
            FormatProfileSummary.of(item)
            for item in rest(intel_api.list_format_profiles, info.context.tenant_id, limit)
        ]

    @strawberry.field
    def format_profile(self, info: Info, id: uuid.UUID) -> FormatProfile:
        return FormatProfile.of(rest(intel_api.get_format_profile, id, info.context.tenant_id))

    @strawberry.field
    def format_envelopes(self, info: Info) -> list[FormatCostEnvelope]:
        return [FormatCostEnvelope.of(item) for item in rest(intel_api.list_format_envelopes, info.context.tenant_id)]

    @strawberry.field
    def format_envelope(self, info: Info, format: str) -> FormatCostEnvelope:
        return FormatCostEnvelope.of(rest(intel_api.get_format_envelope, format, info.context.tenant_id))

    @strawberry.field
    def opportunity_reports(self, info: Info) -> list[OpportunityReportSummary]:
        return [
            OpportunityReportSummary.of(item)
            for item in rest(intel_api.list_opportunity_reports, info.context.tenant_id)
        ]

    @strawberry.field
    def opportunity_report(self, info: Info, id: uuid.UUID) -> OpportunityReport:
        return OpportunityReport.of(rest(intel_api.get_opportunity_report, id, info.context.tenant_id))


@strawberry.type
class IntelMutation:
    @strawberry.mutation
    def research_trends(
        self,
        info: Info,
        queries: list[str],
        per_query: int = 25,
        min_views: int = 10_000,
        shorts: str = "include",
        max_topics: int = 10,
        channel_id: uuid.UUID | None = None,
    ) -> TrendReport:
        req = body(
            intel_service.TrendRequest,
            queries=queries,
            per_query=per_query,
            min_views=min_views,
            shorts=shorts,
            max_topics=max_topics,
            channel_id=channel_id,
        )
        return TrendReport.of(rest(intel_api.create_trend_report, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def delete_trend_report(self, info: Info, id: uuid.UUID) -> bool:
        rest(intel_api.delete_trend_report, id, info.context.tenant_id)
        return True

    @strawberry.mutation
    def discover_outliers(
        self,
        info: Info,
        queries: list[str],
        per_query: int = 25,
        min_views: int = 100_000,
        shorts: str = "include",
    ) -> OutlierReport:
        req = body(
            intel_service.OutlierRequest,
            queries=queries,
            per_query=per_query,
            min_views=min_views,
            shorts=shorts,
        )
        return OutlierReport.of(rest(intel_api.run_outlier_report, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def delete_outlier_report(self, info: Info, id: uuid.UUID) -> bool:
        rest(intel_api.delete_outlier_report, id, info.context.tenant_id)
        return True

    @strawberry.mutation
    def profile_reference(
        self,
        info: Info,
        upload_id: uuid.UUID | None = None,
        media_url: str | None = None,
        transcript: str | None = None,
        scene_threshold: float | None = None,
        idempotency_key: str | None = None,
    ) -> ReferenceProfileJob:
        req = body(
            reference_service.ProfileRequest,
            upload_id=upload_id,
            media_url=media_url,
            transcript=transcript,
            scene_threshold=scene_threshold,
        )
        return ReferenceProfileJob.of(
            rest(intel_api.profile_reference, req, info.context.tenant_id, info.context.db, idempotency_key)
        )

    @strawberry.mutation
    def delete_reference_profile(self, info: Info, id: uuid.UUID) -> bool:
        rest(intel_api.delete_reference_profile, id, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def analyze_reference_format(
        self,
        info: Info,
        reference_profile_id: uuid.UUID | None = None,
        transcript: str | None = None,
        url_or_id: str | None = None,
    ) -> FormatProfile:
        req = body(
            format_service.FormatRequest,
            reference_profile_id=reference_profile_id,
            transcript=transcript,
            url_or_id=url_or_id,
        )
        return FormatProfile.of(rest(intel_api.analyze_reference_format, req, info.context.tenant_id, info.context.db))

    @strawberry.mutation
    def measure_topic_demand(
        self,
        info: Info,
        topics: list[str],
        geo: str = "",
        timeframe: str = "today_3m",
    ) -> list[TopicMeasurement]:
        req = body(intel_service.TopicDemandRequest, topics=topics, geo=geo, timeframe=timeframe)
        return [
            TopicMeasurement.of(item)
            for item in rest(intel_api.topic_demand, req, info.context.tenant_id, info.context.db)
        ]

    @strawberry.mutation
    def research_niche(
        self,
        info: Info,
        niche: str,
        seeds: list[str] | None = None,
        forbidden_topics: list[str] | None = None,
        language: str = "en",
    ) -> list[NicheCandidate]:
        req = body(
            intel_service.NicheRequest,
            niche=niche,
            seeds=seeds or [],
            forbidden_topics=forbidden_topics or [],
            language=language,
        )
        return [
            NicheCandidate.of(item)
            for item in rest(intel_api.research_niche, req, info.context.tenant_id, info.context.db)
        ]

    @strawberry.mutation
    def upsert_format_envelope(
        self,
        info: Info,
        format: str,
        programmatic_min_usd: float,
        programmatic_max_usd: float,
        generative_min_usd: float,
        generative_max_usd: float,
        preferred_mode: str | None = None,
        max_budget_usd: float | None = None,
    ) -> FormatCostEnvelope:
        req = body(
            intel_service.FormatEnvelopeUpsertRequest,
            programmatic_min_usd=programmatic_min_usd,
            programmatic_max_usd=programmatic_max_usd,
            generative_min_usd=generative_min_usd,
            generative_max_usd=generative_max_usd,
            preferred_mode=preferred_mode,
            max_budget_usd=max_budget_usd,
        )
        return FormatCostEnvelope.of(rest(intel_api.put_format_envelope, format, req, info.context.tenant_id))

    @strawberry.mutation
    def delete_format_envelope(self, info: Info, format: str) -> bool:
        rest(intel_api.delete_format_envelope, format, info.context.tenant_id)
        return True

    @strawberry.mutation
    def rank_opportunities(
        self,
        info: Info,
        candidates: list[OpportunityCandidateInput],
        comparable_videos: list[ComparableVideoInput] | None = None,
        format_envelopes: list[FormatCostEnvelopeInput] | None = None,
        channel_id: uuid.UUID | None = None,
        use_offline_provider: bool = False,
    ) -> OpportunityReport:
        req = body(
            intel_service.RankOpportunitiesRequest,
            candidates=_input_dict(candidates),
            comparable_videos=_input_dict(comparable_videos or []),
            format_envelopes=_input_dict(format_envelopes or []),
            channel_id=channel_id,
            use_offline_provider=use_offline_provider,
        )
        return OpportunityReport.of(
            rest(intel_api.rank_opportunities_route, req, info.context.tenant_id, info.context.db)
        )

    @strawberry.mutation
    def delete_opportunity_report(self, info: Info, id: uuid.UUID) -> bool:
        rest(intel_api.delete_opportunity_report, id, info.context.tenant_id)
        return True


QUERY = IntelQuery
MUTATION = IntelMutation
