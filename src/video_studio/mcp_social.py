"""MCP tools for social posts (VS-07-010, VS-09-001): TikTok, Instagram Reels, X and LinkedIn drafts, review, schedule
and status.

Connecting or disconnecting a platform account is a credential operation, so it stays on the CLI
(`video-studio social accounts connect|disconnect`), as docs/MCP.md's excluded routes say. Every tool here is an
ordinary API request with the caller's key, so tenant isolation and quotas apply unchanged.
"""

from typing import Annotated, Literal

from pydantic import Field

AccountPlatform = Literal["tiktok", "instagram", "x", "linkedin"]
PostPlatform = Literal["youtube", "tiktok", "instagram", "x", "linkedin"]
Privacy = Literal["private", "public", "unlisted"]


def register(server, make_client, validate_uuid) -> None:
    @server.tool()
    def list_social_accounts(
        channel_id: Annotated[str, Field(description="Channel profile UUID.")],
    ) -> list:
        """The TikTok, Instagram, X and LinkedIn accounts connected to a channel (names and ids only, never tokens)."""
        return make_client().social_accounts(validate_uuid(channel_id, "channel_id"))

    @server.tool()
    def get_social_account(
        channel_id: Annotated[str, Field(description="Channel profile UUID.")],
        platform: Annotated[AccountPlatform, Field(description="'tiktok', 'instagram', 'x' or 'linkedin'.")],
    ) -> dict:
        """Inspect one connected TikTok, Instagram, X or LinkedIn account on a channel (never returns a token)."""
        return make_client().social_account(validate_uuid(channel_id, "channel_id"), platform)

    @server.tool()
    def create_social_post(
        job_id: Annotated[str, Field(description="Succeeded job UUID whose video will be posted.")],
        platform: Annotated[
            PostPlatform,
            Field(description="'tiktok', 'instagram' (Reels), 'x', 'linkedin' or 'youtube'."),
        ],
        channel_id: Annotated[
            str | None, Field(description="Channel profile UUID (default: the job's channel).")
        ] = None,
        privacy: Annotated[
            Privacy,
            Field(description="TikTok: 'private' or 'public'. Instagram, X, LinkedIn: 'public' only. YouTube: any."),
        ] = "private",
        title: Annotated[str | None, Field(min_length=1, max_length=100, description="Caption title.")] = None,
        description: Annotated[str | None, Field(max_length=5000, description="Description or caption body.")] = None,
        publish_at: Annotated[
            str | None,
            Field(description="ISO 8601 time with an offset; the queue sends the post then, once."),
        ] = None,
        next_slot: Annotated[
            bool, Field(description="Use the channel's next cadence slot instead of publish_at.")
        ] = False,
    ) -> dict:
        """Draft a TikTok, Instagram Reels, X, LinkedIn or YouTube post from a finished job. It stays a draft until
        submitted and approved; approval and a scheduled time are required before the queue sends it."""
        body: dict = {"job_id": validate_uuid(job_id, "job_id"), "platform": platform, "privacy": privacy}
        if channel_id:
            body["channel_id"] = validate_uuid(channel_id, "channel_id")
        if title:
            body["title"] = title
        if description is not None:
            body["description"] = description
        if publish_at:
            body["publish_at"] = publish_at
        if next_slot:
            body["next_slot"] = True
        return make_client().create_publication(body)

    @server.tool()
    def list_social_posts(
        channel_id: Annotated[str | None, Field(description="Only this channel profile UUID.")] = None,
        platform: Annotated[PostPlatform | None, Field(description="Only this platform.")] = None,
        state: Annotated[str | None, Field(description="Only this state, e.g. approved or published.")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Max posts (1-500).")] = 100,
    ) -> list:
        """Posts, newest first, with state, schedule, platform error and post URL once published."""
        channel = validate_uuid(channel_id, "channel_id") if channel_id else None
        return make_client().social_posts(channel_id=channel, platform=platform, state=state, limit=limit)

    @server.tool()
    def get_social_post(post_id: Annotated[str, Field(description="Post UUID.")]) -> dict:
        """One post: state, metadata version, schedule, last error and post URL."""
        return make_client().publication(validate_uuid(post_id, "post_id"))

    @server.tool()
    def submit_social_post(post_id: Annotated[str, Field(description="Draft post UUID.")]) -> dict:
        """Send a draft post for review (draft -> awaiting_review)."""
        return make_client().publication_action(validate_uuid(post_id, "post_id"), "submit")

    @server.tool()
    def approve_social_post(post_id: Annotated[str, Field(description="Post UUID awaiting review.")]) -> dict:
        """Approve the post exactly as it stands now (its metadata version and video checksum). A later edit makes
        this approval invalid; the worker then sends the post at its publish time, once."""
        pid = validate_uuid(post_id, "post_id")
        client = make_client()
        pub = client.publication(pid)
        body = {"metadata_version": pub["metadata_version"], "artifact_sha256": pub["artifact_sha256"]}
        return client.publication_action(pid, "approve", body)

    @server.tool()
    def cancel_social_post(post_id: Annotated[str, Field(description="Post UUID.")]) -> dict:
        """Cancel a post before the worker sends it; it cannot be undone once the platform holds the post."""
        return make_client().publication_action(validate_uuid(post_id, "post_id"), "cancel")

    @server.tool()
    def schedule_social_post(
        post_id: Annotated[str, Field(description="Post UUID.")],
        publish_at: Annotated[
            str | None,
            Field(description="ISO 8601 time with an offset, or null to clear the schedule."),
        ] = None,
    ) -> dict:
        """Set or clear when the queue sends a post. A change drops an earlier approval, so approve again."""
        body = {"publish_at": publish_at}
        return make_client().update_publication(validate_uuid(post_id, "post_id"), body)
