"""Retention-at-timeline-events GraphQL slice (VS-15-011) in full parity with retention_timeline_api."""

from __future__ import annotations

import uuid
from typing import Any

import strawberry
from strawberry.scalars import JSON

from video_studio import retention_timeline_api
from video_studio.gql.context import Info, body, from_rest, rest


@strawberry.type
class RetentionFormatSpecRecord:
    id: str
    tenant_id: str
    format_key: str
    hook_window_s: float
    opening_segment_window_s: float | None
    description: str
    spec_metadata: JSON
    spec_version: str
    created_at: str
    updated_at: str

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionFormatSpecRecord:
        return from_rest(cls, out)


@strawberry.type
class RetentionFormatSpecListResult:
    count: int
    format_specs: list[RetentionFormatSpecRecord]
    spec_version: str

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionFormatSpecListResult:
        return from_rest(
            cls,
            out,
            format_specs=[RetentionFormatSpecRecord.of(s) for s in out.get("format_specs", [])],
        )


@strawberry.type
class RetentionTimelineEvent:
    event_id: str
    event_kind: str
    start_ms: int
    end_ms: int
    start_s: float
    end_s: float
    label: str | None
    asset_id: str | None
    beat_id: str | None

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionTimelineEvent:
        return from_rest(cls, out)


@strawberry.type
class RetentionMappedPoint:
    time_ms: int
    time_s: float
    elapsed_ratio: float
    audience_watch_ratio: float
    relative_retention_performance: float | None
    timeline_event_id: str | None
    timeline_event_kind: str | None
    in_hook_window: bool
    in_opening_segment: bool
    retrieved_at: str
    metric_definition: JSON

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionMappedPoint:
        return from_rest(cls, out)


@strawberry.type
class RetentionWindowSummary:
    status: str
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
    covered_event_ids: list[str]

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionWindowSummary:
        return from_rest(cls, out, covered_event_ids=list(out.get("covered_event_ids", [])))


@strawberry.type
class RetentionEventSummary:
    event_id: str
    event_kind: str
    start_ms: int
    end_ms: int
    start_s: float
    end_s: float
    label: str | None
    asset_id: str | None
    beat_id: str | None
    in_hook_window: bool
    in_opening_segment: bool
    retention_status: str
    point_count: int
    start_watch_ratio: float | None
    end_watch_ratio: float | None
    mean_watch_ratio: float | None
    min_watch_ratio: float | None
    drop_off_ratio: float | None

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionEventSummary:
        return from_rest(cls, out)


@strawberry.type
class RetentionTimelineSnapshot:
    snapshot_id: str
    tenant_id: str
    external_video_id: str
    publication_id: str | None
    job_id: str | None
    youtube_analytics_record_id: str | None
    format_key: str
    format_spec: JSON
    video_duration_ms: int
    video_duration_s: float
    configured_hook_window_s: float
    effective_hook_window_s: float
    opening_segment_window_s: float
    retention_status: str
    retention_available: bool
    source: str
    retrieved_at: str
    period_start: str | None
    period_end: str | None
    point_count: int
    hook_retention_ratio: float | None
    opening_segment_retention_ratio: float | None
    hook_summary: RetentionWindowSummary | None
    opening_segment_summary: RetentionWindowSummary | None
    timeline_events: list[RetentionTimelineEvent]
    event_summaries: list[RetentionEventSummary]
    mapped_points: list[RetentionMappedPoint]
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionTimelineSnapshot:
        raw_hook = out.get("hook_summary")
        raw_open = out.get("opening_segment_summary")
        return from_rest(
            cls,
            out,
            hook_summary=RetentionWindowSummary.of(raw_hook) if raw_hook is not None else None,
            opening_segment_summary=RetentionWindowSummary.of(raw_open) if raw_open is not None else None,
            timeline_events=[RetentionTimelineEvent.of(e) for e in out.get("timeline_events", [])],
            event_summaries=[RetentionEventSummary.of(s) for s in out.get("event_summaries", [])],
            mapped_points=[RetentionMappedPoint.of(p) for p in out.get("mapped_points", [])],
        )


@strawberry.type
class RetentionTimelineListResult:
    count: int
    snapshots: list[RetentionTimelineSnapshot]
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionTimelineListResult:
        return from_rest(
            cls,
            out,
            snapshots=[RetentionTimelineSnapshot.of(s) for s in out.get("snapshots", [])],
        )


@strawberry.type
class RetentionTimelineJobResult:
    job_id: str
    count: int
    snapshots: list[RetentionTimelineSnapshot]
    schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionTimelineJobResult:
        return from_rest(
            cls,
            out,
            snapshots=[RetentionTimelineSnapshot.of(s) for s in out.get("snapshots", [])],
        )


@strawberry.type
class RetentionTimelineDefinitionsResult:
    schema_version: str
    format_spec_schema_version: str
    metric_definitions: JSON

    @classmethod
    def of(cls, out: dict[str, Any]) -> RetentionTimelineDefinitionsResult:
        return from_rest(cls, out)


@strawberry.type
class RetentionTimelineQuery:
    @strawberry.field
    def retention_timeline_definitions(self, info: Info) -> RetentionTimelineDefinitionsResult:
        c = info.context
        return RetentionTimelineDefinitionsResult.of(
            rest(retention_timeline_api.get_retention_timeline_definitions, c.tenant_id)
        )

    @strawberry.field
    def retention_format_specs(self, info: Info) -> RetentionFormatSpecListResult:
        c = info.context
        return RetentionFormatSpecListResult.of(
            rest(retention_timeline_api.list_retention_format_specs, c.tenant_id, c.db)
        )

    @strawberry.field
    def retention_format_spec(self, info: Info, format_key: str) -> RetentionFormatSpecRecord:
        c = info.context
        return RetentionFormatSpecRecord.of(
            rest(retention_timeline_api.get_retention_format_spec, format_key, c.tenant_id, c.db)
        )

    @strawberry.field
    def retention_timeline_snapshots(
        self,
        info: Info,
        job_id: uuid.UUID | None = None,
        publication_id: uuid.UUID | None = None,
        format_key: str | None = None,
        retention_status: str | None = None,
        external_video_id: str | None = None,
        limit: int = 100,
    ) -> RetentionTimelineListResult:
        c = info.context
        out = rest(
            retention_timeline_api.list_retention_timeline_snapshots,
            c.tenant_id,
            c.db,
            job_id=job_id,
            publication_id=publication_id,
            format_key=format_key,
            retention_status=retention_status,  # type: ignore[arg-type]
            external_video_id=external_video_id,
            limit=limit,
        )
        return RetentionTimelineListResult.of(out)

    @strawberry.field
    def retention_timeline_snapshot(self, info: Info, snapshot_id: uuid.UUID) -> RetentionTimelineSnapshot:
        c = info.context
        return RetentionTimelineSnapshot.of(
            rest(retention_timeline_api.get_retention_timeline_snapshot, snapshot_id, c.tenant_id, c.db)
        )

    @strawberry.field
    def retention_timeline_job_snapshots(self, info: Info, job_id: uuid.UUID) -> RetentionTimelineJobResult:
        c = info.context
        return RetentionTimelineJobResult.of(
            rest(retention_timeline_api.get_job_retention_timeline, job_id, c.tenant_id, c.db)
        )


@strawberry.type
class RetentionTimelineMutation:
    @strawberry.mutation
    def upsert_retention_format_spec(
        self,
        info: Info,
        format_key: str,
        hook_window_s: float,
        opening_segment_window_s: float | None = None,
        description: str = "",
        spec_metadata: JSON | None = None,
    ) -> RetentionFormatSpecRecord:
        c = info.context
        payload = body(
            retention_timeline_api.RetentionFormatSpecUpsertIn,
            hook_window_s=hook_window_s,
            opening_segment_window_s=opening_segment_window_s,
            description=description,
            spec_metadata=dict(spec_metadata) if isinstance(spec_metadata, dict) else {},
        )
        return RetentionFormatSpecRecord.of(
            rest(retention_timeline_api.upsert_retention_format_spec, format_key, payload, c.tenant_id, c.db)
        )

    @strawberry.mutation
    def delete_retention_format_spec(self, info: Info, format_key: str) -> bool:
        c = info.context
        rest(retention_timeline_api.delete_retention_format_spec, format_key, c.tenant_id, c.db)
        return True

    @strawberry.mutation
    def map_retention_timeline(self, info: Info, input: JSON) -> RetentionTimelineSnapshot:
        c = info.context
        raw = dict(input) if isinstance(input, dict) else {}
        payload = body(retention_timeline_api.RetentionTimelineMapIn, **raw)
        return RetentionTimelineSnapshot.of(
            rest(retention_timeline_api.map_retention_timeline, payload, c.tenant_id, c.db)
        )

    @strawberry.mutation
    def delete_retention_timeline_snapshot(self, info: Info, snapshot_id: uuid.UUID) -> bool:
        c = info.context
        rest(retention_timeline_api.delete_retention_timeline_snapshot, snapshot_id, c.tenant_id, c.db)
        return True


QUERY = RetentionTimelineQuery
MUTATION = RetentionTimelineMutation
