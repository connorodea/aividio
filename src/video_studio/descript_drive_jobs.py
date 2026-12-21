"""Public job state for workspace imports. The durable manifest stays available after source URLs are discarded."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select

from video_studio.db import Job, JobStatus, Tenant
from video_studio.studio.drive_import import KIND, manifest


class DriveProgress(BaseModel):
    label: str
    percent: int


class DriveMediaOutcome(BaseModel):
    status: Literal["success", "error"]
    duration_seconds: float | None = None
    error_message: str | None = None


class DriveBatchResult(BaseModel):
    status: Literal["success", "partial"]
    media_status: dict[str, DriveMediaOutcome]
    media_seconds_used: float


class DriveFailure(BaseModel):
    status: Literal["error"] = "error"
    error_message: str


class DriveImportStatus(BaseModel):
    job_id: UUID
    job_type: Literal["import/drive_media"] = "import/drive_media"
    job_state: Literal["queued", "running", "stopped", "cancelled"]
    drive_id: UUID
    drive_name: str
    folder_id: str
    created_at: datetime
    stopped_at: datetime | None = None
    progress: DriveProgress | None = None
    result: DriveBatchResult | DriveFailure | None = None


def drive_query(tenant):
    return (
        select(
            Job.id,
            Job.tenant_id,
            Job.status,
            Job.created_at,
            Job.finished_at,
            Job.progress,
            Job.options["folder_id"].as_string().label("folder_id"),
            Tenant.name.label("drive_name"),
        )
        .join(Tenant, Tenant.id == Job.tenant_id)
        .where(Job.kind == KIND, Job.tenant_id == tenant)
    )


def public_drive_job(row, db):
    progress = result = None
    if row.status == JobStatus.RUNNING:
        progress = DriveProgress(label="Importing workspace media", percent=round(100 * max(0, min(row.progress, 1))))
    elif row.status in {JobStatus.SUCCEEDED, JobStatus.FAILED}:
        items = manifest(db, row.id)
        if any(item.state == "success" for item in items):
            result = DriveBatchResult(
                status="success" if all(item.state == "success" for item in items) else "partial",
                media_status={
                    item.reference: DriveMediaOutcome(
                        status="success" if item.state == "success" else "error",
                        duration_seconds=item.duration_ms / 1000 if item.duration_ms is not None else None,
                        error_message=None if item.state == "success" else item.error or "The file was not imported.",
                    )
                    for item in items
                },
                media_seconds_used=sum(item.duration_ms or 0 for item in items if item.state == "success") / 1000,
            )
        else:
            result = DriveFailure(error_message="No media files were imported.")
    return DriveImportStatus(
        job_id=row.id,
        drive_id=row.tenant_id,
        drive_name=row.drive_name,
        folder_id=row.folder_id,
        created_at=row.created_at,
        stopped_at=row.finished_at,
        job_state="stopped" if row.status in {JobStatus.SUCCEEDED, JobStatus.FAILED} else row.status.value,
        progress=progress,
        result=result,
    )
