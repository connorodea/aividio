"""MCP tools for retention at timeline events: per-format hook window specs & mapped snapshots (VS-15-011).

Every tool delegates to the real HTTP API via `Client` with the caller's API key, so tenant isolation,
duration validation, per-format hook window rules, and rate limits apply identically to REST and CLI.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

RetentionStatus = Literal["available", "unavailable"]


def register(server, make_client, validate_uuid) -> None:
    @server.tool()
    def get_retention_timeline_definitions() -> dict:
        """Return canonical retention-at-timeline-events metric definitions and schema version."""
        return make_client().retention_timeline_definitions()

    @server.tool()
    def list_retention_format_specs() -> dict:
        """List this tenant's per-format hook and opening-segment retention window specs."""
        return make_client().list_retention_format_specs()

    @server.tool()
    def get_retention_format_spec(
        format_key: Annotated[str, Field(description="Format key slug (e.g. 'short', 'long_form').")],
    ) -> dict:
        """Inspect one tenant-owned per-format retention window spec (404 cross-tenant)."""
        return make_client().get_retention_format_spec(format_key)

    @server.tool()
    def upsert_retention_format_spec(
        format_key: Annotated[str, Field(description="Format key slug (e.g. 'short', 'long_form').")],
        hook_window_s: Annotated[float, Field(gt=0.0, description="Per-format hook window duration in seconds (> 0).")],
        opening_segment_window_s: Annotated[
            float | None,
            Field(gt=0.0, description="Optional opening-segment window in seconds (>= hook_window_s)."),
        ] = None,
        description: Annotated[str, Field(description="Optional format description.")] = "",
        spec_metadata: Annotated[dict[str, Any] | None, Field(description="Optional metadata object.")] = None,
    ) -> dict:
        """Create or update a tenant-owned per-format hook/opening retention window spec."""
        body: dict[str, Any] = {
            "hook_window_s": hook_window_s,
            "description": description,
        }
        if opening_segment_window_s is not None:
            body["opening_segment_window_s"] = opening_segment_window_s
        if spec_metadata is not None:
            body["spec_metadata"] = spec_metadata
        return make_client().upsert_retention_format_spec(format_key, body)

    @server.tool()
    def delete_retention_format_spec(
        format_key: Annotated[str, Field(description="Format key slug to delete.")],
    ) -> dict:
        """Delete one tenant-owned per-format retention window spec (404 cross-tenant)."""
        make_client().delete_retention_format_spec(format_key)
        return {"deleted": True, "format_key": format_key}

    @server.tool()
    def map_retention_timeline(
        youtube_analytics_record_id: Annotated[
            str | None, Field(description="Optional stored VS-12-007 YouTube Analytics record UUID.")
        ] = None,
        job_id: Annotated[str | None, Field(description="Optional production job UUID.")] = None,
        publication_id: Annotated[str | None, Field(description="Optional publication UUID.")] = None,
        external_video_id: Annotated[str | None, Field(description="Published platform video ID.")] = None,
        format_key: Annotated[str | None, Field(description="Saved per-format retention spec key.")] = None,
        format_spec: Annotated[
            dict[str, Any] | None,
            Field(description="Inline per-format spec containing hook_window_s (or hook.window_s)."),
        ] = None,
        intel_format_spec_id: Annotated[
            str | None, Field(description="Saved tenant intel format spec video ID.")
        ] = None,
        timeline: Annotated[
            dict[str, Any] | None, Field(description="Optional canonical Timeline JSON object.")
        ] = None,
        timeline_events: Annotated[
            list[dict[str, Any]] | None,
            Field(description="Optional explicit scene/shot timeline events array."),
        ] = None,
        video_duration_ms: Annotated[
            int | None, Field(gt=0, description="Video duration in milliseconds (points beyond it are rejected).")
        ] = None,
        retention_curve: Annotated[
            list[dict[str, Any]] | None,
            Field(description="Authorized retention points array, or None/omitted when curve is unavailable."),
        ] = None,
        include_retention_curve_null: Annotated[
            bool,
            Field(description="Set true to explicitly store a missing retention curve as unavailable."),
        ] = False,
        retrieved_at: Annotated[str | None, Field(description="Timezone-aware ISO-8601 retrieval timestamp.")] = None,
        period_start: Annotated[str | None, Field(description="Optional UTC period start date (YYYY-MM-DD).")] = None,
        period_end: Annotated[str | None, Field(description="Optional UTC period end date (YYYY-MM-DD).")] = None,
        source: Annotated[str | None, Field(description="Authorized analytics source name.")] = None,
    ) -> dict:
        """Deterministically map authorized retention points onto timeline events and store snapshot + points."""
        body: dict[str, Any] = {}
        if youtube_analytics_record_id is not None:
            body["youtube_analytics_record_id"] = validate_uuid(
                youtube_analytics_record_id, "youtube_analytics_record_id"
            )
        if job_id is not None:
            body["job_id"] = validate_uuid(job_id, "job_id")
        if publication_id is not None:
            body["publication_id"] = validate_uuid(publication_id, "publication_id")
        if external_video_id is not None:
            body["external_video_id"] = external_video_id
        if format_key is not None:
            body["format_key"] = format_key
        if format_spec is not None:
            body["format_spec"] = format_spec
        if intel_format_spec_id is not None:
            body["intel_format_spec_id"] = intel_format_spec_id
        if timeline is not None:
            body["timeline"] = timeline
        if timeline_events is not None:
            body["timeline_events"] = timeline_events
        if video_duration_ms is not None:
            body["video_duration_ms"] = video_duration_ms
        if retention_curve is not None:
            body["retention_curve"] = retention_curve
        elif include_retention_curve_null:
            body["retention_curve"] = None
        if retrieved_at is not None:
            body["retrieved_at"] = retrieved_at
        if period_start is not None:
            body["period_start"] = period_start
        if period_end is not None:
            body["period_end"] = period_end
        if source is not None:
            body["source"] = source
        return make_client().map_retention_timeline(body)

    @server.tool()
    def list_retention_timeline_snapshots(
        job_id: Annotated[str | None, Field(description="Optional production job UUID filter.")] = None,
        publication_id: Annotated[str | None, Field(description="Optional publication UUID filter.")] = None,
        format_key: Annotated[str | None, Field(description="Optional format key filter.")] = None,
        retention_status: Annotated[
            RetentionStatus | None, Field(description="Optional filter: 'available' or 'unavailable'.")
        ] = None,
        external_video_id: Annotated[str | None, Field(description="Optional external video ID filter.")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum snapshots to return (1-500).")] = 100,
    ) -> dict:
        """List stored retention-at-timeline-events snapshots for the authenticated tenant."""
        return make_client().list_retention_timeline_snapshots(
            job_id=validate_uuid(job_id, "job_id") if job_id is not None else None,
            publication_id=validate_uuid(publication_id, "publication_id") if publication_id is not None else None,
            format_key=format_key,
            retention_status=retention_status,
            external_video_id=external_video_id,
            limit=limit,
        )

    @server.tool()
    def get_retention_timeline_snapshot(
        snapshot_id: Annotated[str, Field(description="Stored retention timeline snapshot UUID.")],
    ) -> dict:
        """Fetch one stored retention timeline snapshot with mapped points, retrieval time, and definitions."""
        return make_client().get_retention_timeline_snapshot(validate_uuid(snapshot_id, "snapshot_id"))

    @server.tool()
    def get_job_retention_timeline(
        job_id: Annotated[str, Field(description="Production job UUID.")],
    ) -> dict:
        """Fetch all retention-at-timeline-events snapshots linked to one tenant-owned production job."""
        return make_client().get_job_retention_timeline(validate_uuid(job_id, "job_id"))

    @server.tool()
    def delete_retention_timeline_snapshot(
        snapshot_id: Annotated[str, Field(description="Stored retention timeline snapshot UUID to delete.")],
    ) -> dict:
        """Delete one tenant-owned retention timeline snapshot and its points (404 cross-tenant)."""
        sid = validate_uuid(snapshot_id, "snapshot_id")
        make_client().delete_retention_timeline_snapshot(sid)
        return {"deleted": True, "snapshot_id": sid}
