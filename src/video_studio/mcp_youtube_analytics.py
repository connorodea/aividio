"""MCP tools for job-linked YouTube Analytics v2 ingestion and format-separated reporting (VS-12-007).

Every tool delegates to the real HTTP API via `Client` with the caller's API key, so tenant isolation,
approval gates (`approve_live_pull` / `dry_run`), quotas, and rate limits apply identically to REST and CLI.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

VideoFormat = Literal["short", "long_form"]


def register(server, make_client, validate_uuid) -> None:
    @server.tool()
    def list_youtube_analytics(
        video_format: Annotated[VideoFormat | None, Field(description="Filter to 'short' or 'long_form'.")] = None,
        job_id: Annotated[str | None, Field(description="Optional production job UUID filter.")] = None,
        publication_id: Annotated[str | None, Field(description="Optional publication UUID filter.")] = None,
        channel_profile_id: Annotated[str | None, Field(description="Optional channel profile UUID filter.")] = None,
        period_start: Annotated[
            str | None, Field(description="Inclusive UTC period start filter (YYYY-MM-DD).")
        ] = None,
        period_end: Annotated[str | None, Field(description="Inclusive UTC period end filter (YYYY-MM-DD).")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum records to return (1-500).")] = 100,
    ) -> dict:
        """List stored YouTube Analytics v2 records tied to production jobs plus separated Shorts/long-form rollups."""
        return make_client().youtube_analytics(
            video_format=video_format,
            job_id=validate_uuid(job_id, "job_id") if job_id is not None else None,
            publication_id=validate_uuid(publication_id, "publication_id") if publication_id is not None else None,
            channel_profile_id=(
                validate_uuid(channel_profile_id, "channel_profile_id") if channel_profile_id is not None else None
            ),
            period_start=period_start,
            period_end=period_end,
            limit=limit,
        )

    @server.tool()
    def get_youtube_analytics_summary(
        channel_profile_id: Annotated[str | None, Field(description="Optional channel profile UUID filter.")] = None,
        period_start: Annotated[
            str | None, Field(description="Inclusive UTC period start filter (YYYY-MM-DD).")
        ] = None,
        period_end: Annotated[str | None, Field(description="Inclusive UTC period end filter (YYYY-MM-DD).")] = None,
    ) -> dict:
        """Return strictly separated Shorts vs long-form YouTube Analytics rollups without fabricated CTR."""
        return make_client().youtube_analytics_summary(
            channel_profile_id=(
                validate_uuid(channel_profile_id, "channel_profile_id") if channel_profile_id is not None else None
            ),
            period_start=period_start,
            period_end=period_end,
        )

    @server.tool()
    def get_youtube_job_analytics(
        job_id: Annotated[str, Field(description="Production job UUID.")],
    ) -> dict:
        """Return YouTube Analytics metrics and retention curves tied to one tenant-owned production job."""
        return make_client().youtube_job_analytics(validate_uuid(job_id, "job_id"))

    @server.tool()
    def get_youtube_analytics_record(
        record_id: Annotated[str, Field(description="Stored YouTube Analytics record UUID.")],
    ) -> dict:
        """Return one stored YouTube Analytics record with retention curve, period, retrieval time, and definitions."""
        return make_client().youtube_analytics_record(validate_uuid(record_id, "record_id"))

    @server.tool()
    def get_youtube_analytics_definitions() -> dict:
        """Return canonical YouTube Analytics metric definitions, units, aggregations, and schema version."""
        return make_client().youtube_analytics_definitions()

    @server.tool()
    def ingest_youtube_analytics(
        days: Annotated[int, Field(ge=1, le=365, description="Lookback window when start_date is omitted.")] = 28,
        start_date: Annotated[str | None, Field(description="Inclusive UTC period start date (YYYY-MM-DD).")] = None,
        end_date: Annotated[str | None, Field(description="Inclusive UTC period end date (YYYY-MM-DD).")] = None,
        publication_id: Annotated[str | None, Field(description="Optional single YouTube publication UUID.")] = None,
        job_id: Annotated[str | None, Field(description="Optional single production job UUID.")] = None,
        channel_profile_id: Annotated[str | None, Field(description="Optional channel profile UUID.")] = None,
        include_retention: Annotated[
            bool, Field(description="Fetch elapsedVideoTimeRatio retention curves when available (default true).")
        ] = True,
        approve_live_pull: Annotated[
            bool, Field(description="Must be true to approve live calls to YouTube Analytics API v2.")
        ] = False,
        dry_run: Annotated[
            bool, Field(description="Preview targets without calling YouTube Analytics API v2.")
        ] = False,
        partial_ok: Annotated[
            bool, Field(description="Continue ingesting sibling videos when one fails (default true).")
        ] = True,
    ) -> dict:
        """Idempotently ingest YouTube Analytics v2 metrics and retention curves tied to production jobs."""
        body: dict[str, object] = {
            "days": days,
            "include_retention": include_retention,
            "approve_live_pull": approve_live_pull,
            "dry_run": dry_run,
            "partial_ok": partial_ok,
        }
        if start_date is not None:
            body["start_date"] = start_date
        if end_date is not None:
            body["end_date"] = end_date
        if publication_id is not None:
            body["publication_id"] = validate_uuid(publication_id, "publication_id")
        if job_id is not None:
            body["job_id"] = validate_uuid(job_id, "job_id")
        if channel_profile_id is not None:
            body["channel_profile_id"] = validate_uuid(channel_profile_id, "channel_profile_id")
        return make_client().ingest_youtube_analytics(body)
