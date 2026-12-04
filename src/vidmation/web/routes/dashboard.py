"""Dashboard route - main landing page."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from vidmation.db.engine import get_session
from vidmation.db.repos import ChannelRepo, JobRepo, VideoRepo
from vidmation.models.job import JobStatus
from vidmation.models.video import VideoStatus
from vidmation.web.templating import get_templates

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard with overview stats and recent activity."""
    templates = get_templates()
    session = get_session()
    try:
        video_repo = VideoRepo(session)
        job_repo = JobRepo(session)
        channel_repo = ChannelRepo(session)

        recent_videos = video_repo.list_all(limit=10, include_clips=False)
        active_jobs = job_repo.list_all(status=JobStatus.RUNNING, limit=5, include_clips=False)
        queued_jobs = job_repo.list_all(status=JobStatus.QUEUED, limit=5, include_clips=False)
        channels = channel_repo.list_all()

        stats = {
            "total_videos": len(video_repo.list_all(limit=1000, include_clips=False)),
            "uploaded_videos": len(video_repo.list_all(status=VideoStatus.UPLOADED, limit=1000, include_clips=False)),
            "active_jobs": len(active_jobs),
            "queued_jobs": len(queued_jobs),
            "channels": len(channels),
        }

        return templates.TemplateResponse(
            "dashboard.html",
            {
                "request": request,
                "stats": stats,
                "recent_videos": recent_videos,
                "active_jobs": active_jobs,
                "queued_jobs": queued_jobs,
                "channels": channels,
            },
        )
    finally:
        session.close()
