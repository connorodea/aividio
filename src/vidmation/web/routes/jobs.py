"""Job monitoring routes."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from vidmation.db.engine import get_session
from vidmation.db.repos import JobRepo
from vidmation.models.job import JobStatus, JobType
from vidmation.web.templating import get_templates

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def job_list(request: Request, status: str | None = None):
    """List all jobs with optional status filter."""
    templates = get_templates()
    session = get_session()
    try:
        repo = JobRepo(session)
        filter_status = JobStatus(status) if status else None
        jobs = repo.list_all(status=filter_status, limit=50, include_clips=False)
        return templates.TemplateResponse(
            "jobs/list.html",
            {
                "request": request,
                "jobs": jobs,
                "current_status": status,
                "statuses": [s.value for s in JobStatus],
            },
        )
    finally:
        session.close()


@router.get("/{job_id}", response_class=HTMLResponse)
async def job_detail(request: Request, job_id: str):
    """Job detail page with progress and logs."""
    templates = get_templates()
    session = get_session()
    try:
        repo = JobRepo(session)
        job = repo.get(job_id)
        if not job or job.job_type == JobType.CLIP_FROM_SOURCE:
            return HTMLResponse("Job not found", status_code=404)
        return templates.TemplateResponse(
            "jobs/detail.html",
            {"request": request, "job": job},
        )
    finally:
        session.close()
