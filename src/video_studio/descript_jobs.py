"""Public import and editing jobs with tenant-scoped project visibility and stable keyset pagination."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import String, and_, cast, func, select, tuple_

from video_studio.api import DbSession, TenantId, cancel_job
from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus, utcnow
from video_studio.descript_agent_jobs import AgentStatus, agent_query, public_agent_job
from video_studio.descript_drive_jobs import DriveImportStatus, drive_query, public_drive_job
from video_studio.descript_http import DescriptRoute, error_responses, project_url
from video_studio.descript_pagination import Pagination, Timestamp, decode_cursor, encode_cursor
from video_studio.descript_publish_jobs import PublishStatus, public_publish_job, publish_query
from video_studio.studio.import_reservation import RESERVATION

router = APIRouter(route_class=DescriptRoute)
JobType = Literal["import/project_media", "import/drive_media", "agent", "publish"]
_CURSOR_DATES = TypeAdapter(tuple[Timestamp, Timestamp])


class ImportProgress(BaseModel):
    label: str
    percent: int


class ImportedMedia(BaseModel):
    status: Literal["success"] = "success"
    duration_seconds: float | None = None


class CreatedComposition(BaseModel):
    id: UUID
    name: str


class ImportSuccess(BaseModel):
    status: Literal["success"] = "success"
    media_status: dict[str, ImportedMedia]
    media_seconds_used: int
    created_compositions: list[CreatedComposition] | None = None


class ImportFailure(BaseModel):
    status: Literal["error"] = "error"
    error_message: str = "The media import failed."


class ImportJob(BaseModel):
    job_id: UUID
    job_type: Literal["import/project_media"] = "import/project_media"
    job_state: Literal["queued", "running", "stopped", "cancelled"]
    drive_id: UUID
    created_at: datetime
    stopped_at: datetime | None = None
    project_id: UUID
    project_url: str
    progress: ImportProgress | None = None
    result: ImportSuccess | ImportFailure | None = None


class JobPage(BaseModel):
    data: list[ImportJob | AgentStatus | PublishStatus | DriveImportStatus]
    pagination: Pagination


def _imports(tenant_id: UUID):
    """Check the ownership of historical result references before returning linked metadata."""
    return (
        select(
            Job.id,
            Job.tenant_id,
            Job.status,
            Job.stage,
            Job.progress,
            Job.created_at,
            Job.finished_at,
            Job.result["media_ms"].label("media_ms"),
            Job.result["created_compositions"].label("created_compositions"),
            Job.result["composition_sources"].label("composition_sources"),
            Job.result["source_durations_ms"].label("source_durations_ms"),
            Job.result["composition_name"].as_string().label("composition_name"),
            StudioProject.id.label("project_id"),
            Upload.filename,
            Upload.duration_ms,
        )
        .join(
            StudioProject,
            and_(
                cast(StudioProject.id, String)
                == func.coalesce(Job.options[RESERVATION].as_string(), Job.result["project_id"].as_string()),
                StudioProject.tenant_id == Job.tenant_id,
                StudioProject.deleted_at.is_(None),
            ),
        )
        .outerjoin(
            Upload,
            and_(
                cast(Upload.id, String) == Job.result["upload_id"].as_string(),
                Upload.tenant_id == Job.tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
                Job.status == JobStatus.SUCCEEDED,
            ),
        )
        .where(Job.tenant_id == tenant_id, Job.kind == "studio_import")
    )


def _public_job(row) -> ImportJob:
    progress = result = None
    if row.status == JobStatus.RUNNING:
        # Expose stage names only. Native details and diagnostics can include private source data.
        label = {
            "download": "Downloading media",
            "check": "Checking media",
            "transcribe": "Transcribing media",
            "compose": "Assembling clips",
            "speakers": "Grouping speakers",
        }.get(row.stage, "Importing media")
        progress = ImportProgress(label=label, percent=round(max(0.0, min(row.progress, 1.0)) * 100))
    elif row.status == JobStatus.SUCCEEDED:
        ms = row.media_ms if type(row.media_ms) is int and row.media_ms >= 0 else row.duration_ms
        # Some legacy rows have neither duration. Preserve their terminal state and omit the incomplete result.
        if ms is not None and ms >= 0:
            media = {row.filename: ImportedMedia(duration_seconds=ms / 1000)} if row.filename else {}
            compositions = row.created_compositions if isinstance(row.created_compositions, list) else None
            source_durations = (
                row.source_durations_ms if isinstance(row.source_durations_ms, dict) else row.composition_sources
            )
            if isinstance(source_durations, dict):
                media = {
                    name: ImportedMedia(duration_seconds=duration / 1000) for name, duration in source_durations.items()
                }
                if row.composition_name:
                    compositions = [CreatedComposition(id=row.project_id, name=row.composition_name)]
            result = ImportSuccess(
                media_status=media, media_seconds_used=(ms + 999) // 1000, created_compositions=compositions
            )
    elif row.status == JobStatus.FAILED:
        result = ImportFailure()
    terminal = row.status in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}
    return ImportJob(
        job_id=row.id,
        drive_id=row.tenant_id,
        project_id=row.project_id,
        project_url=project_url(row.project_id),
        job_state="stopped" if row.status in {JobStatus.SUCCEEDED, JobStatus.FAILED} else row.status.value,
        created_at=row.created_at.astimezone(UTC),
        stopped_at=row.finished_at.astimezone(UTC) if terminal and row.finished_at else None,
        progress=progress,
        result=result,
    )


@router.get("/jobs", response_model_exclude_none=True, operation_id="listJobs", responses=error_responses(400))
def list_import_jobs(
    tenant_id: TenantId,
    db: DbSession,
    project_id: UUID | None = None,
    job_type: Annotated[JobType | None, Query(alias="type")] = None,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    created_after: Timestamp | None = None,
    created_before: Timestamp | None = None,
) -> JobPage:
    """List recent imports and agent edits with an accessible project, newest first."""
    as_of = utcnow()
    filters = ["jobs-v1", tenant_id, project_id, job_type, created_after, created_before]
    scope = hashlib.sha256(json.dumps(filters, default=str).encode()).digest()
    if cursor is not None:
        position, job_id = decode_cursor(cursor, scope, "text")
        # The signed snapshot fixes both default bounds and the admissible lookback for all subsequent pages.
        try:
            as_of, created_at = _CURSOR_DATES.validate_python(position.split("|"))
            oldest = as_of - timedelta(days=30)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(400, "Invalid pagination cursor.") from exc
    else:
        oldest = as_of - timedelta(days=30)
    since = created_after or as_of - timedelta(days=7)
    until = created_before or as_of
    if since < oldest or since >= until:
        raise HTTPException(400, "Invalid job date range. The maximum lookback is 30 days.")
    if cursor is not None:
        if not since < created_at < until:
            raise HTTPException(400, "Invalid pagination cursor.")
    # Bound each source at limit+1 before merging the two disjoint job kinds. Both share the same keyset.
    matches = []
    for family, build, serialize in (
        ("import/project_media", _imports, _public_job),
        ("import/drive_media", drive_query, lambda row: public_drive_job(row, db)),
        ("agent", agent_query, lambda row: public_agent_job(row, db)),
        ("publish", publish_query, lambda row: public_publish_job(row, db)),
    ):
        if job_type not in (None, family) or (project_id is not None and family == "import/drive_media"):
            continue
        query = build(tenant_id).where(Job.created_at > since, Job.created_at < until)
        if cursor is not None:
            query = query.where(tuple_(Job.created_at, Job.id) < (created_at, job_id))
        if project_id is not None:
            query = query.where(StudioProject.id == project_id)
        rows = db.execute(query.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit + 1))
        matches.extend((row, serialize) for row in rows)
    matches.sort(key=lambda item: (item[0].created_at, item[0].id), reverse=True)
    next_cursor = None
    if len(matches) > limit:
        matches = matches[:limit]
        last = matches[-1][0]
        position = f"{as_of.isoformat()}|{last.created_at.astimezone(UTC).isoformat()}"
        next_cursor = encode_cursor(scope, position, last.id)
    return JobPage(data=[serialize(row) for row, serialize in matches], pagination=Pagination(next_cursor=next_cursor))


@router.get(
    "/jobs/{job_id}", response_model_exclude_none=True, operation_id="getJob", responses=error_responses(400, 404)
)
def get_job(
    job_id: UUID, tenant_id: TenantId, db: DbSession
) -> ImportJob | AgentStatus | PublishStatus | DriveImportStatus:
    drive = db.execute(drive_query(tenant_id).where(Job.id == job_id)).one_or_none()
    if drive is not None:
        return public_drive_job(drive, db)
    publication = db.execute(publish_query(tenant_id).where(Job.id == job_id)).one_or_none()
    if publication is not None:
        return public_publish_job(publication, db)
    agent = db.execute(agent_query(tenant_id).where(Job.id == job_id)).one_or_none()
    return public_agent_job(agent, db) if agent is not None else get_import_job(job_id, tenant_id, db)


def get_import_job(job_id: UUID, tenant_id: UUID, db) -> ImportJob:
    row = db.execute(_imports(tenant_id).where(Job.id == job_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Job not found.")
    return _public_job(row)


@router.delete(
    "/jobs/{job_id}",
    status_code=204,
    operation_id="cancelJob",
    response_class=Response,
    responses=error_responses(400, 404, 409),
)
def cancel_public_job(job_id: UUID, tenant_id: TenantId, db: DbSession) -> Response:
    """Cancel a queued job immediately, or request a stop at the running worker's next checkpoint."""
    row = db.execute(
        select(Job.status, Job.kind)
        .where(
            Job.id == job_id,
            Job.tenant_id == tenant_id,
            Job.kind.in_(("studio_import", "studio_drive_import", "studio_agent_edit", "studio_publish")),
        )
        .with_for_update()
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Job not found.")
    visible = {
        "studio_drive_import": drive_query,
        "studio_agent_edit": agent_query,
        "studio_publish": publish_query,
        "studio_import": _imports,
    }[row.kind]
    if db.execute(visible(tenant_id).where(Job.id == job_id)).one_or_none() is None:
        raise HTTPException(404, "Job not found.")
    if row.status != JobStatus.CANCELLED:
        cancel_job(job_id, tenant_id, db)
    return Response(status_code=204)
