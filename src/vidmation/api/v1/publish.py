"""Queue owned videos for upload to YouTube."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from vidmation.api.v1.schemas import (
    ErrorResponse,
    PublishRequest,
    PublishResponse,
)
from vidmation.auth.dependencies import require_active_user
from vidmation.db.engine import get_session
from vidmation.db.repos import JobRepo
from vidmation.models.channel import Channel
from vidmation.models.job import JobStatus, JobType
from vidmation.models.user import User
from vidmation.models.video import Video, VideoStatus
from vidmation.services.clipsmachine.jobs import PLAN_KEY, clip_metadata

router = APIRouter(prefix="/publish", tags=["publish"])

# Supported platforms
SUPPORTED_PLATFORMS = {"youtube"}


# ---------------------------------------------------------------------------
# POST /publish — queue an upload
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=PublishResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def publish_video(
    body: PublishRequest,
    user: User = Depends(require_active_user),
):
    """Queue an existing owned video for private upload to its connected YouTube channel."""
    # --- Validate platforms ---
    invalid_platforms = set(body.platforms) - SUPPORTED_PLATFORMS
    if invalid_platforms:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported platform(s): {', '.join(sorted(invalid_platforms))}. "
            f"Supported: {', '.join(sorted(SUPPORTED_PLATFORMS))}",
        )

    if not body.platforms:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one platform must be specified",
        )

    # The worker can publish an owned render. Local file paths are operator inputs.
    if body.video_path or not body.video_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Supply an owned video_id. Server file paths cannot be published through this API.",
        )

    # --- Must provide channel_id or channel_name ---
    if not body.channel_id and not body.channel_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either 'channel_id' or 'channel_name' must be provided",
        )

    if body.schedule:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Scheduled publishing requires a verified scheduler.",
        )

    session = get_session()
    try:
        # --- Resolve channel (user-scoped) ---
        channel = _resolve_channel(session, user.id, body.channel_id, body.channel_name)

        # --- Verify YouTube connection for YouTube publishes ---
        if "youtube" in body.platforms and not channel.is_youtube_connected:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Channel '{channel.name}' is not connected to YouTube. "
                        "Complete YouTube authorization for this channel first."
                ),
            )

        # --- Resolve the existing video record ---
        video = _resolve_video(session, user.id, channel.id, body)

        # --- Override metadata if provided ---
        if body.title is not None:
            video.title = body.title
        if body.description is not None:
            video.description = body.description
        if body.tags is not None:
            video.tags = body.tags

        session.commit()
        session.refresh(video)

        # --- Create an upload/publish job ---
        job_repo = JobRepo(session)
        job = job_repo.create(
            video_id=video.id,
            job_type=JobType.UPLOAD_ONLY,
            status=JobStatus.QUEUED,
        )

        # --- Fire webhook ---
        try:
            from vidmation.api.webhooks import WebhookManager

            wh = WebhookManager()
            wh.fire_sync(
                "video.publish_requested",
                {
                    "video_id": video.id,
                    "channel_id": channel.id,
                    "platforms": body.platforms,
                    "scheduled_at": None,
                },
            )
        except Exception:
            pass  # Webhook delivery is best-effort

        return PublishResponse(
            video_id=video.id,
            channel_id=channel.id,
            youtube_video_id=video.youtube_video_id,
            youtube_url=video.youtube_url,
            platforms=body.platforms,
            status="queued",
            job_id=job.id,
        )

    finally:
        session.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_channel(
    session, user_id: str, channel_id: str | None, channel_name: str | None
) -> Channel:
    """Look up a channel by ID or name, ensuring it belongs to the user."""
    if channel_id:
        stmt = select(Channel).where(
            Channel.id == channel_id,
            Channel.user_id == user_id,
            Channel.is_active.is_(True),
        )
    else:
        stmt = select(Channel).where(
            Channel.name == channel_name,
            Channel.user_id == user_id,
            Channel.is_active.is_(True),
        )

    channel = session.scalars(stmt).first()
    if channel is None:
        identifier = channel_id or channel_name
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{identifier}' not found or not owned by you",
        )
    return channel


def _resolve_video(
    session, user_id: str, channel_id: str, body: PublishRequest
) -> Video:
    """Find an owned and rendered video on the selected channel."""
    stmt = select(Video).where(
        Video.id == body.video_id,
        Video.user_id == user_id,
        Video.channel_id == channel_id,
    )
    video = session.scalars(stmt).first()
    if video is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Video not found on the selected channel",
        )
    if PLAN_KEY in clip_metadata(video):
        raise HTTPException(409, "Download individual clips from the clip collection")
    if video.status not in (VideoStatus.READY, VideoStatus.UPLOADED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Video must be ready or uploaded before publishing",
        )
    return video
