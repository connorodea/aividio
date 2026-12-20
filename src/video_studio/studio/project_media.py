"""Tenant-visible original uploads shared by project detail, search and the project's source opener."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import String, and_, cast, func, or_, select

from video_studio.db import Job, JobStatus, StudioProject, StudioProjectSource, Upload, UploadStatus
from video_studio.ingest import clean_filename, upload_kind


class ProjectSourceFile(BaseModel):
    asset_id: UUID
    name: str
    type: Literal["audio", "video", "image"]
    duration: float | None


def project_uploads(tenant_id: UUID):
    p, s, u = StudioProject, StudioProjectSource, Upload
    # Even if every historical original disappeared before membership was introduced, its verified
    # assembly receipt still identifies this project's master. An ordinary upload with the same name is valid.
    assembly_master = (
        select(Job.id)
        .where(
            Job.tenant_id == tenant_id,
            Job.status == JobStatus.SUCCEEDED,
            or_(
                and_(
                    Job.kind == "owned_composition",
                    Job.options["project_id"].as_string() == cast(p.id, String),
                    Job.result["master_upload_id"].as_string() == cast(p.upload_id, String),
                ),
                and_(
                    Job.kind == "studio_import",
                    Job.result["composition_name"].as_string().is_not(None),
                    Job.options["reserved_project_id"].as_string() == cast(p.id, String),
                    Job.result["upload_id"].as_string() == cast(p.upload_id, String),
                ),
            ),
        )
        .exists()
    )
    return (
        select(
            p.id.label("project_id"),
            u.id.label("asset_id"),
            s.name.label("retained_name"),
            u.filename,
            u.duration_ms,
            func.coalesce(u.completed_at, u.created_at).label("updated_at"),
        )
        .select_from(p)
        .outerjoin(s, and_(s.project_id == p.id, s.pending_job_id.is_(None)))
        .join(u, u.id == func.coalesce(s.upload_id, p.upload_id))
        .where(
            p.tenant_id == tenant_id,
            p.deleted_at.is_(None),
            u.tenant_id == tenant_id,
            u.status == UploadStatus.READY,
            u.deleted_at.is_(None),
            or_(s.upload_id.is_not(None), ~assembly_master),
        )
    )


def source_file(row) -> ProjectSourceFile:
    kind = upload_kind(row.filename)
    return ProjectSourceFile(
        asset_id=row.asset_id,
        name=row.retained_name or clean_filename(row.filename),
        type=kind,
        duration=row.duration_ms / 1000 if row.duration_ms is not None and kind != "image" else None,
    )
