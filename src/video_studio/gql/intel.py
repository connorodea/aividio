"""Intel slice: trend/topic research, YouTube outlier discovery, reference inspection, and quota via REST handlers."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

import strawberry

from video_studio import intel_api, intel_service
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


QUERY = IntelQuery
MUTATION = IntelMutation
