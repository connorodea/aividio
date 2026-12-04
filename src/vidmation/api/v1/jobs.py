"""Job API endpoints — multi-tenant list, detail, cancel, retry, and logs.

Jobs are scoped to the authenticated user by joining through the video's user_id.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select, update

from vidmation.api.v1.schemas import (
    ErrorResponse,
    JobListResponse,
    JobLogEntry,
    JobLogsResponse,
    JobProgressResponse,
    JobResponse,
)
from vidmation.auth.dependencies import require_active_user
from vidmation.db.engine import get_session
from vidmation.db.repos import JobRepo, VideoRepo
from vidmation.models.job import Job, JobStatus, JobType
from vidmation.models.user import User
from vidmation.models.video import Video, VideoStatus
from vidmation.services.clipsmachine import jobs as clip_jobs

router = APIRouter(prefix="/jobs", tags=["jobs"])


# ---------------------------------------------------------------------------
# GET /jobs — paginated list (user-scoped via video ownership)
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=JobListResponse,
)
async def list_jobs(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(None, alias="status"),
    video_id: str | None = Query(None),
    job_type: str | None = Query(None),
    user: User = Depends(require_active_user),
):
    """List jobs with pagination and optional filters (user-scoped)."""
    session = get_session()
    try:
        # Join through Video to scope by user
        stmt = (
            select(Job)
            .join(Video, Job.video_id == Video.id)
            .where(Video.user_id == user.id)
            .order_by(Job.created_at.desc())
        )

        if status_filter:
            stmt = stmt.where(Job.status == JobStatus(status_filter))
        if video_id:
            stmt = stmt.where(Job.video_id == video_id)
        if job_type:
            stmt = stmt.where(Job.job_type == JobType(job_type))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = session.execute(count_stmt).scalar() or 0

        offset = (page - 1) * per_page
        stmt = stmt.offset(offset).limit(per_page)
        jobs = list(session.scalars(stmt).all())

        total_pages = max(1, (total + per_page - 1) // per_page)

        return JobListResponse(
            items=[JobResponse.model_validate(j) for j in jobs],
            total=total,
            page=page,
            per_page=per_page,
            total_pages=total_pages,
        )
    finally:
        session.close()


# ---------------------------------------------------------------------------
# GET /jobs/{id} — job detail with progress (user-scoped)
# ---------------------------------------------------------------------------


@router.get(
    "/{job_id}",
    response_model=JobResponse,
    responses={404: {"model": ErrorResponse}},
)
async def get_job(
    job_id: str,
    user: User = Depends(require_active_user),
):
    """Get full details and progress for a single job."""
    session = get_session()
    try:
        job = _get_user_job(session, job_id, user.id)
        return JobResponse.model_validate(job)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# POST /jobs/{id}/cancel (user-scoped)
# ---------------------------------------------------------------------------


@router.post(
    "/{job_id}/cancel",
    response_model=JobProgressResponse,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def cancel_job(
    job_id: str,
    user: User = Depends(require_active_user),
):
    """Cancel a queued or running job."""
    session = get_session()
    try:
        job = _get_user_job(session, job_id, user.id, lock=True)

        if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot cancel job with status '{job.status.value}'",
            )

        now = datetime.now(timezone.utc)
        if job.job_type == JobType.CLIP_FROM_SOURCE:
            if not JobRepo(session).transition(
                job.id, (JobStatus.QUEUED, JobStatus.RUNNING), JobStatus.CANCELLED, completed_at=now
            ):
                raise HTTPException(409, "The clip job is already finished")
            video = session.get(Video, job.video_id)
            if video is not None and clip_jobs.clip_metadata(video).get(clip_jobs.ACTIVE_JOB_KEY) == job.id:
                video.status, video.error_message = VideoStatus.FAILED, "Clipping was cancelled"
        else:
            job.status, job.completed_at = JobStatus.CANCELLED, now
        session.commit()
        session.refresh(job)

        return JobProgressResponse(
            id=job.id,
            status=job.status.value,
            current_stage=job.current_stage,
            progress_pct=job.progress_pct,
            started_at=job.started_at,
            completed_at=job.completed_at,
            error_detail=job.error_detail,
        )
    finally:
        session.close()


# ---------------------------------------------------------------------------
# POST /jobs/{id}/retry (user-scoped)
# ---------------------------------------------------------------------------


@router.post(
    "/{job_id}/retry",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def retry_job(
    job_id: str,
    user: User = Depends(require_active_user),
):
    """Retry a failed or cancelled job, creating a new job record."""
    session = get_session()
    try:
        original = _get_user_job(session, job_id, user.id, lock=True)

        if original.status not in (JobStatus.FAILED, JobStatus.CANCELLED):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only FAILED or CANCELLED jobs can be retried (current: {original.status.value})",
            )

        if original.job_type == JobType.CLIP_FROM_SOURCE:
            video = session.get(Video, original.video_id)
            if video is None:
                raise HTTPException(404, "Video not found")
            try:
                clip_jobs.clip_plan(video)
            except ValueError:
                raise HTTPException(409, "This clip job has no saved source request") from None
            new_id = str(uuid4())
            metadata = {**clip_jobs.clip_metadata(video), clip_jobs.ACTIVE_JOB_KEY: new_id}
            updated = session.scalar(
                update(Video)
                .where(Video.id == video.id, Video.script_json[clip_jobs.ACTIVE_JOB_KEY].as_string() == original.id)
                .values(script_json=metadata, status=VideoStatus.DRAFT, error_message=None)
                .returning(Video.id)
            )
            if updated is None:
                raise HTTPException(409, "Retry the latest clip job")
            new_job = Job(id=new_id, video_id=video.id, job_type=JobType.CLIP_FROM_SOURCE, status=JobStatus.QUEUED)
            session.add(new_job)
            session.commit()
            return JobResponse.model_validate(new_job)

        job_repo = JobRepo(session)
        new_job = job_repo.create(
            video_id=original.video_id,
            job_type=original.job_type,
            status=JobStatus.QUEUED,
            resume_from_stage=original.current_stage or None,
        )

        # Reset the associated video to draft so the pipeline can proceed
        video_repo = VideoRepo(session)
        video_repo.update_status(original.video_id, VideoStatus.DRAFT)

        return JobResponse.model_validate(new_job)

    finally:
        session.close()


# ---------------------------------------------------------------------------
# GET /jobs/{id}/logs — job execution logs (user-scoped)
# ---------------------------------------------------------------------------


@router.get(
    "/{job_id}/logs",
    response_model=JobLogsResponse,
    responses={404: {"model": ErrorResponse}},
)
async def get_job_logs(
    job_id: str,
    user: User = Depends(require_active_user),
):
    """Get execution logs for a job.

    Note: In the current implementation logs are synthesized from job metadata.
    A future release will store granular log entries in a dedicated table.
    """
    session = get_session()
    try:
        job = _get_user_job(session, job_id, user.id)

        # Build a synthetic log from available metadata
        logs: list[JobLogEntry] = []

        logs.append(
            JobLogEntry(
                timestamp=job.created_at,
                level="INFO",
                message=f"Job created: type={job.job_type.value}",
            )
        )

        if job.started_at:
            logs.append(
                JobLogEntry(
                    timestamp=job.started_at,
                    level="INFO",
                    message="Job started",
                )
            )

        if job.current_stage:
            ts = job.started_at or job.created_at
            logs.append(
                JobLogEntry(
                    timestamp=ts,
                    level="INFO",
                    message=f"Stage: {job.current_stage} (progress: {job.progress_pct}%)",
                )
            )

        if job.status == JobStatus.COMPLETED and job.completed_at:
            logs.append(
                JobLogEntry(
                    timestamp=job.completed_at,
                    level="INFO",
                    message="Job completed successfully",
                )
            )

        if job.status == JobStatus.FAILED:
            ts = job.completed_at or job.created_at
            logs.append(
                JobLogEntry(
                    timestamp=ts,
                    level="ERROR",
                    message=f"Job failed: {job.error_detail or 'unknown error'}",
                )
            )

        if job.status == JobStatus.CANCELLED and job.completed_at:
            logs.append(
                JobLogEntry(
                    timestamp=job.completed_at,
                    level="WARNING",
                    message="Job cancelled",
                )
            )

        return JobLogsResponse(job_id=job.id, logs=logs)

    finally:
        session.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_user_job(session, job_id: str, user_id: str, *, lock: bool = False) -> Job:
    """Load a job and verify it belongs to a video owned by the given user.

    Raises 404 if the job doesn't exist or the associated video isn't owned by the user.
    """
    stmt = (
        select(Job)
        .join(Video, Job.video_id == Video.id)
        .where(
            Job.id == job_id,
            Video.user_id == user_id,
        )
    )
    if lock:
        stmt = stmt.with_for_update(of=Job)
    job = session.scalars(stmt).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job
