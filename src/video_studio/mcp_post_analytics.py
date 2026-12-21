"""MCP tools for post analytics sync into A/B experiments and stats (VS-09-002).

Every tool delegates to the real HTTP API via `Client` with the caller's API key, so tenant isolation,
approval gates (`approve_live_pull` / `dry_run`), quotas, and rate limits apply identically to REST and CLI.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

PostPlatform = Literal["youtube", "tiktok", "instagram"]
VariantKey = Literal["A", "B", "C", "D"]


def register(server, make_client, validate_uuid) -> None:
    @server.tool()
    def get_post_analytics(
        days: Annotated[int, Field(ge=1, le=365, description="Lookback window in days (1-365).")] = 30,
        platform: Annotated[PostPlatform | None, Field(description="Optional platform filter.")] = None,
    ) -> dict:
        """Per-post views, watch time, likes, comments, shares, engagement rate, and honest CTR across platforms."""
        return make_client().post_analytics(days=days, platform=platform)

    @server.tool()
    def get_publication_analytics(
        publication_id: Annotated[str, Field(description="Publication UUID.")],
        days: Annotated[int, Field(ge=1, le=365, description="Lookback window in days (1-365).")] = 30,
    ) -> dict:
        """Aggregated and daily metrics for one published post owned by the caller's tenant."""
        return make_client().post_analytics_item(validate_uuid(publication_id, "publication_id"), days=days)

    @server.tool()
    def sync_post_analytics(
        days: Annotated[int, Field(ge=1, le=365, description="Lookback window when start_date is omitted.")] = 30,
        start_date: Annotated[str | None, Field(description="Inclusive UTC start date (YYYY-MM-DD).")] = None,
        end_date: Annotated[str | None, Field(description="Inclusive UTC end date (YYYY-MM-DD).")] = None,
        platform: Annotated[PostPlatform | None, Field(description="Optional platform filter.")] = None,
        publication_id: Annotated[str | None, Field(description="Optional single publication UUID.")] = None,
        approve_live_pull: Annotated[
            bool, Field(description="Must be true to approve live calls to external platform analytics APIs.")
        ] = False,
        dry_run: Annotated[bool, Field(description="Preview targets without making external API calls.")] = False,
        partial_ok: Annotated[
            bool, Field(description="Continue syncing sibling posts when one post fails (default true).")
        ] = True,
    ) -> dict:
        """Pull daily post metrics from YouTube, TikTok, or Instagram into tenant stats and linked experiments."""
        body: dict[str, object] = {
            "days": days,
            "approve_live_pull": approve_live_pull,
            "dry_run": dry_run,
            "partial_ok": partial_ok,
        }
        if start_date is not None:
            body["start_date"] = start_date
        if end_date is not None:
            body["end_date"] = end_date
        if platform is not None:
            body["platform"] = platform
        if publication_id is not None:
            body["publication_id"] = validate_uuid(publication_id, "publication_id")
        return make_client().sync_post_analytics(body)

    @server.tool()
    def list_experiment_publications(
        experiment_id: Annotated[str, Field(description="Experiment UUID.")],
    ) -> dict:
        """List published posts linked to an experiment's variants with their synced post metrics."""
        return make_client().experiment_publications(validate_uuid(experiment_id, "experiment_id"))

    @server.tool()
    def bind_experiment_publication(
        experiment_id: Annotated[str, Field(description="Experiment UUID.")],
        publication_id: Annotated[str, Field(description="Owned publication UUID.")],
        variant: Annotated[VariantKey, Field(description="Experiment variant key ('A', 'B', 'C', or 'D').")],
    ) -> dict:
        """Bind a tenant-owned published post to one variant of an A/B experiment."""
        return make_client().bind_experiment_publication(
            validate_uuid(experiment_id, "experiment_id"),
            {"publication_id": validate_uuid(publication_id, "publication_id"), "variant": variant},
        )

    @server.tool()
    def sync_experiment_analytics(
        experiment_id: Annotated[str, Field(description="Experiment UUID.")],
        days: Annotated[int, Field(ge=1, le=365, description="Lookback window when start_date is omitted.")] = 30,
        start_date: Annotated[str | None, Field(description="Inclusive UTC start date (YYYY-MM-DD).")] = None,
        end_date: Annotated[str | None, Field(description="Inclusive UTC end date (YYYY-MM-DD).")] = None,
        platform: Annotated[PostPlatform | None, Field(description="Optional platform filter.")] = None,
        approve_live_pull: Annotated[
            bool, Field(description="Must be true to approve live calls to external platform analytics APIs.")
        ] = False,
        dry_run: Annotated[bool, Field(description="Preview targets without making external API calls.")] = False,
        partial_ok: Annotated[
            bool, Field(description="Continue syncing sibling variants when one post fails (default true).")
        ] = True,
    ) -> dict:
        """Pull platform metrics for an experiment's published variants into A/B observations."""
        body: dict[str, object] = {
            "days": days,
            "approve_live_pull": approve_live_pull,
            "dry_run": dry_run,
            "partial_ok": partial_ok,
        }
        if start_date is not None:
            body["start_date"] = start_date
        if end_date is not None:
            body["end_date"] = end_date
        if platform is not None:
            body["platform"] = platform
        return make_client().sync_experiment_analytics(validate_uuid(experiment_id, "experiment_id"), body)
