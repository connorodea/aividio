"""Authenticated workspace and project detail for the Descript API 1.2 adapter."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from video_studio.api import DbSession, TenantId
from video_studio.db import (
    Job,
    JobStatus,
    StudioNamedComposition,
    StudioProject,
    StudioProjectSource,
    Tenant,
    Upload,
    UploadStatus,
)
from video_studio.descript_http import DescriptRoute, error_responses
from video_studio.descript_publish import _receipt
from video_studio.descript_publish_model import PublishedPage, PublishedRevision
from video_studio.ingest import upload_kind
from video_studio.studio.project_media import project_uploads, source_file
from video_studio.studio.sources import OUTPUT_NAMES
from video_studio.studio_api import owned_project

router = APIRouter(route_class=DescriptRoute)


class DriveStatus(BaseModel):
    drive_id: UUID
    drive_name: str
    api_version: str


@router.get("/status", operation_id="getStatus", responses=error_responses())
def drive_status(tenant_id: TenantId, db: DbSession) -> DriveStatus:
    """Identify the workspace associated with this bearer key."""
    tenant = db.get_one(Tenant, tenant_id)
    return DriveStatus(drive_id=tenant.id, drive_name=tenant.name, api_version="1.2")


class MediaFile(BaseModel):
    type: Literal["audio", "video", "image", "sequence", "other"]
    duration: float | None = None


class Composition(BaseModel):
    id: UUID
    name: str
    duration: float | None = None
    media_type: str | None = None


class PublishedComposition(BaseModel):
    share_url: str
    composition_id: UUID
    access_level: Literal["public", "unlisted", "drive", "private", "password"]
    media_type: Literal["video", "audio", "audiogram"]
    published_at: datetime
    updated_at: datetime
    name: str


class ProjectDetail(BaseModel):
    id: UUID
    name: str
    drive_id: UUID
    created_at: datetime
    updated_at: datetime
    folder_path: str | None = None
    media_files: dict[str, MediaFile]
    compositions: list[Composition]
    publishes: list[PublishedComposition]


def _publishes(db: Session, project: StudioProject) -> list[PublishedComposition]:
    first = aliased(PublishedRevision)
    first_seen = select(func.min(first.published_at)).where(first.page_id == PublishedPage.id).scalar_subquery()
    rows = db.execute(
        select(PublishedPage, PublishedRevision.title, PublishedRevision.published_at, first_seen)
        .join(PublishedRevision, PublishedRevision.job_id == PublishedPage.current_job_id)
        .join(Job, Job.id == PublishedPage.current_job_id)
        .where(
            PublishedPage.project_id == project.id,
            PublishedRevision.page_id == PublishedPage.id,
            Job.tenant_id == project.tenant_id,
            Job.status == JobStatus.SUCCEEDED,
            Job.purged_at.is_(None),
        )
        .order_by(PublishedRevision.published_at.desc(), PublishedPage.id)
    )
    return [
        PublishedComposition(
            share_url=_receipt(page).share_url,
            composition_id=project.id,
            access_level=page.access_level,
            media_type=page.media_type,
            published_at=created,
            updated_at=max(published, page.sharing_revoked_at or published),
            name=title,
        )
        for page, title, published, created in rows
    ]


def _source_media(db: Session, project: StudioProject) -> tuple[dict[str, MediaFile], str | None]:
    stmt = project_uploads(project.tenant_id).where(StudioProject.id == project.id)
    sources = [source_file(row) for row in db.execute(stmt.order_by(stmt.selected_columns.retained_name))]
    if sources or project.upload_id is not None or project.source_job_id is None:
        return {source.name: MediaFile(type=source.type, duration=source.duration) for source in sources}, None
    job = db.scalar(
        select(Job).where(
            Job.id == project.source_job_id,
            Job.tenant_id == project.tenant_id,
            Job.status == JobStatus.SUCCEEDED,
            Job.purged_at.is_(None),
            ~select(StudioProjectSource.upload_id)
            .where(StudioProjectSource.project_id == project.id, StudioProjectSource.pending_job_id.is_(None))
            .exists(),
        )
    )
    if job is None or not job.result:
        return {}, None
    if job.kind in {"video", "studio_animate"}:
        # These two pipelines always finish by verifying output.mp4.
        name = "output.mp4"
    elif job.kind in {"studio_render", "studio_revoice", "studio_cleanup"}:
        name = job.result.get("file")
    else:
        return {}, None
    if name not in OUTPUT_NAMES:
        return {}, None
    duration_ms = job.result.get("duration_ms", project.duration_ms)
    output = MediaFile(
        type="audio" if name == "output.m4a" else "video",
        duration=duration_ms / 1000 if duration_ms is not None else None,
    )
    return {name: output}, output.type


def composition_name(db: Session, project: StudioProject) -> str | None:
    return (
        db.scalar(
            select(Job.result["composition_name"].as_string())
            .where(
                Job.kind == "studio_import",
                Job.tenant_id == project.tenant_id,
                Job.status == JobStatus.SUCCEEDED,
                Job.options["reserved_project_id"].as_string() == str(project.id),
                Job.result["upload_id"].as_string() == str(project.upload_id),
                Job.result["composition_name"].as_string().is_not(None),
            )
            .limit(1)
        )
        if project.upload_id
        else None
    )


@router.get(
    "/projects/{project_id}",
    response_model_exclude_none=True,
    operation_id="getProject",
    responses=error_responses(400, 404),
)
def project_detail(project_id: UUID, tenant_id: TenantId, db: DbSession) -> ProjectDetail:
    """Read this workspace's project, its source metadata and its current cut."""
    project = owned_project(db, tenant_id, project_id)
    media_files, job_media_type = _source_media(db, project)
    master_name = (
        db.scalar(
            select(Upload.filename).where(
                Upload.id == project.upload_id,
                Upload.tenant_id == tenant_id,
                Upload.status.in_([UploadStatus.READY, UploadStatus.DELETED]),
            )
        )
        if project.upload_id
        else None
    )
    duration_ms = (project.edl or {}).get("duration_ms", project.duration_ms)
    default_name = composition_name(db, project)
    composition = Composition(
        id=project.id,
        name=default_name or project.name,
        duration=duration_ms / 1000 if duration_ms is not None else None,
        media_type=upload_kind(master_name) if master_name else "video" if default_name else job_media_type,
    )
    return ProjectDetail(
        id=project.id,
        name=project.name,
        drive_id=project.tenant_id,
        created_at=project.created_at.astimezone(UTC),
        updated_at=project.updated_at.astimezone(UTC),
        folder_path=project.folder.strip("/") or None,
        media_files=media_files,
        compositions=[
            composition,
            *(
                Composition(id=c.id, name=c.name, duration=c.duration_ms / 1000, media_type="video")
                for c in db.execute(
                    select(StudioNamedComposition.id, StudioNamedComposition.name, StudioNamedComposition.duration_ms)
                    .where(StudioNamedComposition.project_id == project.id)
                    .order_by(StudioNamedComposition.name)
                )
            ),
        ],
        publishes=_publishes(db, project),
    )
