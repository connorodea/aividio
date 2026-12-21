"""Create and poll a single-composition publication using the normal metered Studio worker."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, and_, cast, select

from video_studio.api import DbSession, TenantId
from video_studio.db import Job, JobStatus, StudioProject, Tenant, Upload, UploadStatus, utcnow
from video_studio.descript_callbacks import CallbackUrl, check_callback_replay
from video_studio.descript_export import _select_composition
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses, project_url
from video_studio.descript_publish import _receipt, signed_media
from video_studio.descript_publish_model import PublishedPage, PublishedRevision
from video_studio.ingest import is_audio
from video_studio.render import RenderError
from video_studio.studio.render import PUBLISH_SHORT_SIDES, scaled_size
from video_studio.studio_api import IdempotencyKey, owned_project, queue
from video_studio.usage import lock_tenant

router = APIRouter(route_class=DescriptRoute)
MediaType = Literal["Audio", "Video"]


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    callback_url: CallbackUrl = Field(default_factory=lambda: None)
    project_id: UUID
    composition_id: OptionalField[str] = Field(default_factory=lambda: None, max_length=2048)
    media_type: OptionalField[MediaType] = Field(default_factory=lambda: None)
    resolution: OptionalField[Literal["480p", "720p", "1080p", "1440p", "4K"]] = Field(default_factory=lambda: None)
    access_level: Literal["public", "unlisted", "drive", "private"] = "private"


class PublishReceipt(BaseModel):
    job_id: UUID
    drive_id: UUID
    drive_name: str
    project_id: UUID
    project_url: str


class PublishingProgress(BaseModel):
    label: str
    percent: int
    composition_id: str


class PublishSuccess(BaseModel):
    status: Literal["success"] = "success"
    composition_id: str
    share_url: str
    media_type: MediaType
    download_url: str | None = None
    download_url_expires_at: datetime | None = None


class PublishFailure(BaseModel):
    status: Literal["error"] = "error"
    error_message: str = "Studio could not publish this composition."


class PublishStatus(BaseModel):
    job_id: UUID
    job_type: Literal["publish"] = "publish"
    job_state: Literal["queued", "running", "stopped", "cancelled"]
    created_at: datetime
    stopped_at: datetime | None = None
    drive_id: UUID
    project_id: UUID
    project_url: str
    progress: PublishingProgress | None = None
    result: PublishSuccess | PublishFailure | None = None


def _snapshot(db, project, request):
    if project.upload_id:
        asset = db.scalar(
            select(Upload).where(
                Upload.id == project.upload_id,
                Upload.tenant_id == project.tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
        )
        if asset is None:
            raise HTTPException(422, "This composition has no ready source.")
        video, audio, digest = not is_audio(asset.filename), asset.has_audio, asset.sha256
        width, height = asset.width, asset.height
    elif project.source_job_id:
        rendered = db.scalar(
            select(Job).where(
                Job.id == project.source_job_id,
                Job.tenant_id == project.tenant_id,
                Job.status == JobStatus.SUCCEEDED,
                Job.purged_at.is_(None),
            )
        )
        facts = (rendered.result or {}) if rendered else {}
        video, audio, digest = facts.get("file") == "output.mp4", facts.get("has_audio"), facts.get("sha256")
        width, height = facts.get("width"), facts.get("height")
    else:
        raise HTTPException(422, "This composition has no ready source.")
    if not digest:
        raise HTTPException(422, "Publishing requires a verified source.")
    media_type = request.media_type or ("Video" if video else "Audio")
    if media_type == "Video" and not video:
        raise HTTPException(422, "This composition has no video track.")
    if media_type == "Audio" and (audio is False or request.resolution):
        raise HTTPException(422, "Audio publication needs an audio track and no video resolution.")
    if request.resolution:
        if not width or not height:
            raise HTTPException(422, "The video source has no verified dimensions.")
        short_side = PUBLISH_SHORT_SIDES[request.resolution]
        # Upload rows store coded dimensions, not pixel aspect ratio. The UHD worker verifies the probed
        # display aspect before allocating an output frame, including for rotated anamorphic originals.
        if not project.upload_id or short_side <= 1080:
            try:
                scaled_size(width, height, short_side)
            except RenderError as exc:
                raise HTTPException(422, str(exc)) from None
    return {
        "project_id": str(project.id),
        "_publish_request": request.model_dump(mode="json", exclude_none=True, exclude={"callback_url"}),
        "_publish_source": {
            "upload_id": str(project.upload_id or ""),
            "job_id": str(project.source_job_id or ""),
            "sha256": digest,
            "edl": project.edl,
            "transcript": project.transcript,
            "duration_ms": project.duration_ms,
            "title": project.name,
        },
        "media_type": media_type,
        "resolution": request.resolution,
        "normalize": False,  # Publishing preserves the cut's gain, including a silent audio-only composition.
    }


@router.post(
    "/jobs/publish", status_code=201, operation_id="publishJob", responses=error_responses(400, 403, 404, 409, 422)
)
def create_publish(
    body: PublishRequest, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> PublishReceipt:
    if body.access_level == "drive":
        raise HTTPException(403, "Drive membership sharing is unavailable.")
    lock_tenant(db, tenant_id)
    project = owned_project(db, tenant_id, body.project_id, lock=True)
    _select_composition(project.id, body.composition_id, missing_status=404)
    previous = None
    if idempotency_key:
        previous = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
    if previous is not None:
        if previous.kind != "studio_publish" or previous.options.get("_publish_request") != body.model_dump(
            mode="json", exclude_none=True, exclude={"callback_url"}
        ):
            raise HTTPException(409, "Idempotency key was used for a different request.")
        check_callback_replay(db, previous.id, tenant_id, body.callback_url)
        jid = previous.id
    else:
        options = _snapshot(db, project, body)
        jid = queue(
            db, tenant_id, "studio_publish", project.name, options, idempotency_key, callback_url=body.callback_url
        ).id
    return PublishReceipt(
        job_id=jid,
        drive_id=tenant_id,
        drive_name=db.get_one(Tenant, tenant_id).name,
        project_id=project.id,
        project_url=project_url(project.id),
    )


def publish_query(tenant_id: UUID):
    return (
        select(
            Job.id,
            Job.tenant_id,
            Job.status,
            Job.progress,
            Job.detail,
            Job.created_at,
            Job.finished_at,
            StudioProject.id.label("project_id"),
            PublishedPage.id.label("page_id"),
            PublishedRevision.retain_until,
        )
        .join(
            StudioProject,
            and_(
                cast(StudioProject.id, String) == Job.options["project_id"].as_string(),
                StudioProject.tenant_id == Job.tenant_id,
                StudioProject.deleted_at.is_(None),
            ),
        )
        .outerjoin(PublishedRevision, PublishedRevision.job_id == Job.id)
        .outerjoin(
            PublishedPage,
            and_(PublishedPage.id == PublishedRevision.page_id, PublishedPage.project_id == StudioProject.id),
        )
        .where(Job.tenant_id == tenant_id, Job.kind == "studio_publish")
    )


def public_publish_job(row, db) -> PublishStatus:
    state = {JobStatus.QUEUED: "queued", JobStatus.RUNNING: "running", JobStatus.CANCELLED: "cancelled"}.get(
        row.status, "stopped"
    )
    result = progress = None
    if state == "running":
        progress = PublishingProgress(
            label="Rendering composition", percent=round(100 * row.progress), composition_id=str(row.project_id)
        )
    if state == "stopped":
        result = PublishFailure()
        if row.status == JobStatus.SUCCEEDED and row.page_id:
            page = db.get(PublishedPage, row.page_id)
            if page:
                result = PublishSuccess(
                    composition_id=str(row.project_id),
                    media_type=page.media_type.title(),
                    share_url=_receipt(page).share_url,
                )
                if row.retain_until is None or row.retain_until > utcnow():
                    result.download_url, result.download_url_expires_at = signed_media(
                        page, row.id, row.tenant_id, until=row.retain_until
                    )
    return PublishStatus(
        job_id=row.id,
        job_state=state,
        created_at=row.created_at,
        stopped_at=row.finished_at,
        drive_id=row.tenant_id,
        project_id=row.project_id,
        project_url=project_url(row.project_id),
        progress=progress,
        result=result,
    )


def private_job_files(db, tenant_id: UUID, jid: UUID):
    from video_studio.api import DownloadLinks

    row = db.execute(publish_query(tenant_id).where(Job.id == jid)).one_or_none()
    if row is None or row.page_id is None:
        raise HTTPException(404, "Published render not found.")
    page = db.get_one(PublishedPage, row.page_id)
    url, expires = signed_media(page, jid, tenant_id, until=row.retain_until)
    if url is None or expires is None:
        raise HTTPException(410, "The publication download has expired.")
    name = "output.mp4" if page.media_type == "video" else "output.m4a"
    return DownloadLinks(
        expires_in=max(0, int(expires.timestamp()) - int(utcnow().timestamp())),
        files={name: url, "transcript.vtt": url + "?captions=true"},
    )
