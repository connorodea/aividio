"""MCP tools for internet clip sourcing, fair-use guardrails, takedowns, and storyboard plans."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field


def register(server, make_client, validate_uuid) -> None:
    @server.tool()
    def clip_sources_search(
        query: Annotated[str, Field(min_length=2, max_length=500, description="Topic, event, or keyword query.")],
        sources: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional source adapters: youtube_cc, wikimedia, public_domain, "
                    "internet_archive, pexels, pixabay, youtube, web_video."
                )
            ),
        ] = None,
        web_urls: Annotated[list[str] | None, Field(description="Optional public HTTPS web video page URLs.")] = None,
        cc_only: Annotated[bool, Field(description="Only return licensed/CC/public-domain clips.")] = False,
        limit: Annotated[int, Field(ge=1, le=50, description="Max candidates (1-50).")] = 15,
        include_blocked: Annotated[bool, Field(description="Include blocked sources marked as blocked.")] = False,
    ) -> dict:
        """Search official APIs and web pages for ranked video clip candidates with license detection."""
        return make_client().clip_sources_search(
            query,
            sources=sources,
            web_urls=web_urls,
            cc_only=cc_only,
            limit=limit,
            include_blocked=include_blocked,
        )

    @server.tool()
    def clip_sources_fetch(
        source_url: Annotated[str, Field(min_length=8, max_length=2048, description="Public HTTPS clip source URL.")],
        segment_in_ms: Annotated[int, Field(ge=0, description="Segment start offset in ms.")] = 0,
        segment_out_ms: Annotated[int, Field(gt=0, description="Segment end offset in ms.")] = 8000,
        platform: Annotated[str | None, Field(max_length=64, description="Optional platform label.")] = None,
        channel_owner: Annotated[
            str | None, Field(max_length=255, description="Channel or creator attribution.")
        ] = None,
        title: Annotated[str | None, Field(max_length=500, description="Clip title.")] = None,
        license_detected: Annotated[str | None, Field(max_length=64, description="Detected license token.")] = None,
        source_duration_ms: Annotated[int | None, Field(gt=0, description="Full source video duration in ms.")] = None,
        has_real_person: Annotated[bool, Field(description="True if clip depicts a real person.")] = False,
    ) -> dict:
        """Fetch a bounded clip segment under SSRF, DRM, blocked-source, and fair-use guardrails,
        registering it in the media library with full provenance."""
        return make_client().clip_sources_fetch(
            source_url,
            segment_in_ms=segment_in_ms,
            segment_out_ms=segment_out_ms,
            platform=platform,
            channel_owner=channel_owner,
            title=title,
            license_detected=license_detected,
            source_duration_ms=source_duration_ms,
            has_real_person=has_real_person,
        )

    @server.tool()
    def clip_sources_list(
        use_mode: Annotated[
            Literal["licensed", "fair_use_excerpt"] | None,
            Field(description="Filter by use_mode ('licensed' or 'fair_use_excerpt')."),
        ] = None,
        platform: Annotated[str | None, Field(max_length=64, description="Filter by platform.")] = None,
        include_taken_down: Annotated[bool, Field(description="Include clips disabled by takedowns.")] = False,
        limit: Annotated[int, Field(ge=1, le=200, description="Max clips (1-200).")] = 50,
    ) -> dict:
        """List sourced internet clips registered in this tenant's media library with provenance and license mode."""
        return make_client().clip_sources_list(
            use_mode=use_mode,
            platform=platform,
            include_taken_down=include_taken_down,
            limit=limit,
        )

    @server.tool()
    def clip_source_get(
        clip_id: Annotated[str, Field(description="Sourced clip UUID.")],
    ) -> dict:
        """Inspect one sourced internet clip and its full provenance record."""
        return make_client().clip_source_get(validate_uuid(clip_id, "clip_id"))

    @server.tool()
    def clip_sources_takedown(
        reason: Annotated[str, Field(min_length=3, max_length=2000, description="Takedown reason.")],
        clip_id: Annotated[str | None, Field(description="Optional sourced clip UUID.")] = None,
        source_url: Annotated[str | None, Field(max_length=2048, description="Optional source URL.")] = None,
        domain: Annotated[str | None, Field(max_length=255, description="Optional source domain.")] = None,
        channel_owner: Annotated[str | None, Field(max_length=255, description="Optional channel/owner.")] = None,
        claimant: Annotated[str | None, Field(max_length=255, description="Optional claimant name.")] = None,
        block_future: Annotated[bool, Field(description="Add source to blocked-source list (default true).")] = True,
    ) -> dict:
        """Record a takedown, disable matching clips for future renders, block future sourcing,
        and flag affected jobs and publications."""
        cid = validate_uuid(clip_id, "clip_id") if clip_id is not None else None
        return make_client().clip_sources_takedown(
            reason=reason,
            clip_id=cid,
            source_url=source_url,
            domain=domain,
            channel_owner=channel_owner,
            claimant=claimant,
            block_future=block_future,
        )

    @server.tool()
    def clip_policy_get() -> dict:
        """Read this tenant's clip-sourcing fair-use guardrail policy and recent audit trail entries."""
        return make_client().clip_policy_get()

    @server.tool()
    def clip_policy_update(
        max_excerpt_seconds: Annotated[float | None, Field(ge=1.0, le=120.0)] = None,
        max_unlicensed_ratio: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
        max_source_coverage_ratio: Annotated[float | None, Field(ge=0.05, le=0.95)] = None,
        require_commentary_overlay: bool | None = None,
        require_attribution_overlay: bool | None = None,
        block_full_length_reposts: bool | None = None,
        block_music_only: bool | None = None,
        allow_web_video_fallback: bool | None = None,
        human_approval_required: bool | None = None,
        reason: Annotated[str, Field(max_length=1000, description="Audit reason for policy update.")] = "",
    ) -> dict:
        """Update this tenant's fair-use guardrail limits; every change is logged in an immutable audit trail."""
        patch: dict[str, Any] = {}
        for k, v in (
            ("max_excerpt_seconds", max_excerpt_seconds),
            ("max_unlicensed_ratio", max_unlicensed_ratio),
            ("max_source_coverage_ratio", max_source_coverage_ratio),
            ("require_commentary_overlay", require_commentary_overlay),
            ("require_attribution_overlay", require_attribution_overlay),
            ("block_full_length_reposts", block_full_length_reposts),
            ("block_music_only", block_music_only),
            ("allow_web_video_fallback", allow_web_video_fallback),
            ("human_approval_required", human_approval_required),
        ):
            if v is not None:
                patch[k] = v
        if reason:
            patch["reason"] = reason
        return make_client().clip_policy_update(patch)

    @server.tool()
    def clip_guardrails_validate(
        storyboard: Annotated[dict | None, Field(description="Storyboard draft object to validate.")] = None,
        render_spec: Annotated[dict | None, Field(description="RenderSpec v1 object to validate.")] = None,
    ) -> dict:
        """Validate a storyboard draft or RenderSpec against fair-use guardrails, takedowns,
        blocked sources, and likeness safety."""
        return make_client().clip_validate(storyboard=storyboard, render_spec=render_spec)

    @server.tool()
    def clip_plan_create(
        topic: Annotated[str, Field(min_length=3, max_length=500, description="Video topic.")],
        brief: Annotated[str, Field(min_length=3, max_length=4000, description="Commentary brief.")],
        clip_ids: Annotated[list[str] | None, Field(description="Optional sourced clip UUIDs to merge.")] = None,
        search_sources: Annotated[list[str] | None, Field(description="Optional search adapters.")] = None,
        research_source_ids: Annotated[list[str] | None, Field(description="Optional VS-12-005 source IDs.")] = None,
        target_duration_ms: Annotated[int, Field(ge=5000, le=600_000)] = 30_000,
    ) -> dict:
        """Run the clip-sourcing agent flow (brief -> research -> clip search -> storyboard draft)
        and park at the human approval gate."""
        validated_clips = [validate_uuid(cid, "clip_id") for cid in (clip_ids or [])] or None
        return make_client().clip_plan_create(
            topic=topic,
            brief=brief,
            clip_ids=validated_clips,
            search_sources=search_sources,
            research_source_ids=research_source_ids,
            target_duration_ms=target_duration_ms,
        )

    @server.tool()
    def clip_plan_realtime(
        trend_report_id: Annotated[str | None, Field(description="Saved VS-09-008 trend report UUID.")] = None,
        breaking_topic: Annotated[
            str | None, Field(max_length=500, description="Breaking-news topic override.")
        ] = None,
        suggestion_index: Annotated[int, Field(ge=0, le=50)] = 0,
        clip_ids: Annotated[list[str] | None, Field(description="Optional sourced clip UUIDs.")] = None,
        search_sources: Annotated[list[str] | None, Field(description="Optional search adapters.")] = None,
    ) -> dict:
        """Real-time mode: trigger a clip-sourced breaking-news commentary storyboard draft from trend research."""
        trid = validate_uuid(trend_report_id, "trend_report_id") if trend_report_id is not None else None
        validated_clips = [validate_uuid(cid, "clip_id") for cid in (clip_ids or [])] or None
        return make_client().clip_plan_realtime(
            trend_report_id=trid,
            breaking_topic=breaking_topic,
            suggestion_index=suggestion_index,
            clip_ids=validated_clips,
            search_sources=search_sources,
        )

    @server.tool()
    def clip_plan_approve(
        plan_id: Annotated[str, Field(description="Storyboard plan UUID.")],
        content_hash: Annotated[str, Field(min_length=16, max_length=64, description="Draft content_hash.")],
        notes: Annotated[str, Field(max_length=1000, description="Approval notes.")] = "",
        queue_render: Annotated[bool, Field(description="Queue a render job upon approval.")] = False,
    ) -> dict:
        """Approve a clip-sourced storyboard draft at the human approval gate (re-checks guardrails & takedowns)."""
        return make_client().clip_plan_approve(
            validate_uuid(plan_id, "plan_id"),
            content_hash=content_hash,
            notes=notes,
            queue_render=queue_render,
        )
