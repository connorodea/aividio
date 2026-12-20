"""Eligibility and filename reservations for imports into a live, upload-backed project."""

from fastapi import HTTPException
from sqlalchemy import and_, delete, select

from video_studio.db import Job, JobStatus, StudioProject, StudioProjectSource, Upload, UploadStatus
from video_studio.studio.import_reservation import RESERVATION
from video_studio.studio.project_media import project_uploads, source_file


def ready_project(db, tenant_id, project_id, *, lock=False):
    stmt = select(StudioProject).where(
        StudioProject.id == project_id, StudioProject.tenant_id == tenant_id, StudioProject.deleted_at.is_(None)
    )
    project = db.scalar(stmt.with_for_update() if lock else stmt)
    if project is None:
        raise HTTPException(404, "Project not found.")
    master = db.scalar(
        select(Upload.id).where(
            Upload.id == project.upload_id,
            Upload.tenant_id == tenant_id,
            Upload.status == UploadStatus.READY,
            Upload.deleted_at.is_(None),
        )
    )
    if master is None:
        raise HTTPException(409, "This project needs a ready uploaded master before adding sources.")
    return project


def available_names(db, project, names, *, publishing=False):
    """Check requested names under the project lock, releasing deleted memberships only at publication."""
    member = StudioProjectSource
    requested = (member.project_id == project.id, member.name.in_(names))
    deleted_original = and_(
        member.pending_job_id.is_(None),
        member.upload_id.in_(
            select(Upload.id).where(
                Upload.tenant_id == project.tenant_id,
                Upload.status == UploadStatus.DELETED,
                Upload.deleted_at.is_not(None),
            )
        ),
    )
    if publishing:
        # Only the current project's name is reclaimed. Its old upload and historical job receipts keep their IDs.
        db.execute(delete(member).where(*requested, deleted_original))
    taken = set(db.scalars(select(member.name).where(*requested, ~deleted_original)))
    stmt = project_uploads(project.tenant_id).where(StudioProject.id == project.id)
    original = None
    for row in db.execute(stmt):
        if row.retained_name is None:
            original = source_file(row)
            taken.add(original.name)
    if not publishing:
        # The tenant/project lock serializes reservations. Terminal jobs release their names automatically.
        active = select(Job.options["_composition"]["inputs"]).where(
            Job.tenant_id == project.tenant_id,
            Job.kind == "studio_import",
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
            Job.options[RESERVATION].as_string() == str(project.id),
            Job.options["_composition"]["existing_project"].as_boolean().is_(True),
        )
        for inputs in db.scalars(active):
            taken.update(inputs)
    if taken.intersection(names):
        raise HTTPException(400, "A media filename already exists or is being imported into this project.")
    return original
