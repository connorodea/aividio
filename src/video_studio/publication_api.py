"""Publication records over HTTP (docs/PUBLICATIONS.md).

POST   /v1/publications                  draft from a succeeded job's output.mp4 (409 if this video already has one);
                                         "platform": youtube (default), tiktok, instagram, x or linkedin
GET    /v1/publications                  this tenant's records (?channel_id=, ?state=, ?platform=)
GET    /v1/publications/{id}
PATCH  /v1/publications/{id}             edit metadata or publish_at; a material edit drops the approval
POST   /v1/publications/{id}/submit      draft -> awaiting_review
POST   /v1/publications/{id}/approve     approve the exact metadata_version and artifact_sha256 you reviewed
POST   /v1/publications/{id}/cancel
POST   /v1/publications/{id}/reconcile   ask YouTube about a saved upload session; never uploads
POST   /v1/publications/{id}/resolve     operator answer: the video id found on the channel, or confirmed_absent
"""

import json
import logging
import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from video_studio import channels, publications
from video_studio.api import DbSession, TenantId, _owned_job
from video_studio.channels import ChannelConfig
from video_studio.config import get_settings
from video_studio.db import JobStatus, Publication, PublicationState
from video_studio.metadata import publish_description, publish_tags
from video_studio.observability import audit
from video_studio.storage import job_dir
from video_studio.validation_errors import public_errors

log = logging.getLogger(__name__)
router = APIRouter()
VIDEO_FILE = "output.mp4"


class PublicationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: uuid.UUID
    # youtube, or a social platform whose account is connected to the channel (social_api.py).
    platform: Literal["youtube", "tiktok", "instagram", "x", "linkedin"] = "youtube"
    # Defaults to the channel the job was made for. A different channel than the job's is refused.
    channel_id: uuid.UUID | None = None
    # Default: the job's metadata.json (title, description, hashtags), else the job's topic.
    title: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] | None = Field(default=None, max_length=60)
    privacy: str = Field(default="private", pattern=r"^(private|unlisted|public)$")
    publish_at: datetime | None = None
    # Schedule at the channel's next cadence slot instead of giving publish_at.
    next_slot: bool = False


class PublicationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=5000)
    tags: list[str] | None = Field(default=None, max_length=60)
    privacy: str | None = Field(default=None, pattern=r"^(private|unlisted|public)$")
    # null clears the schedule.
    publish_at: datetime | None = None


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metadata_version: int = Field(ge=1)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{6,32}$")
    confirmed_absent: bool = False


class PublicationOut(BaseModel):
    id: uuid.UUID
    channel_id: uuid.UUID
    job_id: uuid.UUID | None
    platform: str
    state: PublicationState
    metadata: dict
    metadata_version: int
    artifact_sha256: str
    approved_metadata_version: int | None
    approved_at: datetime | None
    publish_at: datetime | None
    # publish_at as wall-clock time in the channel's timezone, for people.
    publish_at_local: str | None
    display_timezone: str
    external_video_id: str | None
    # Where the post is, once the platform says (social posts; YouTube records leave it empty).
    post_url: str | None
    has_upload_session: bool
    attempts: int
    next_attempt_at: datetime | None
    last_error: str | None
    last_error_kind: str | None
    created_at: datetime
    updated_at: datetime


def _out(pub: Publication) -> PublicationOut:
    local = None
    if pub.publish_at is not None:
        local = pub.publish_at.astimezone(ZoneInfo(pub.display_timezone)).isoformat()
    return PublicationOut(
        id=pub.id,
        channel_id=pub.channel_profile_id,
        job_id=pub.job_id,
        platform=pub.platform,
        state=pub.state,
        metadata=pub.meta,
        metadata_version=pub.metadata_version,
        artifact_sha256=pub.artifact_sha256,
        approved_metadata_version=pub.approved_metadata_version,
        approved_at=pub.approved_at,
        publish_at=pub.publish_at,
        publish_at_local=local,
        display_timezone=pub.display_timezone,
        external_video_id=pub.external_video_id,
        post_url=pub.post_url,
        has_upload_session=bool(pub.upload_session_sealed),
        attempts=pub.attempts,
        next_attempt_at=pub.next_attempt_at,
        last_error=pub.last_error,
        last_error_kind=pub.last_error_kind,
        created_at=pub.created_at,
        updated_at=pub.updated_at,
    )


def _owned(db, tenant_id: uuid.UUID, pub_id: uuid.UUID, *, lock: bool = True) -> Publication:
    q = select(Publication).where(Publication.id == pub_id, Publication.tenant_id == tenant_id)
    if lock:
        q = q.with_for_update()
    pub = db.execute(q).scalar_one_or_none()
    if pub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "publication not found")
    return pub


def _refused(exc: Exception) -> HTTPException:
    """A 422 for metadata that fails validation. Pydantic's text form repeats the submitted value (input_value),
    so a model error is sent as loc/msg/type items; a plain ValueError or PublicationError is already a fixed text."""
    if isinstance(exc, PydanticValidationError):
        return HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(exc.errors(include_url=False, include_context=False))
        )
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


def _conflict(exc: publications.PublicationError) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, str(exc))


def _job_metadata(directory) -> dict:
    try:
        data = json.loads((directory / "metadata.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _hashtags(found: dict) -> list[str]:
    """Transcript tags (or the hashtags for a job made before them), as YouTube tags."""
    return publish_tags(found)[:60]


@router.post("/v1/publications", status_code=status.HTTP_201_CREATED, response_model=PublicationOut)
def create_publication(body: PublicationCreate, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    job = _owned_job(db, tenant_id, body.job_id)
    if job.status != JobStatus.SUCCEEDED or job.purged_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "only a succeeded job whose files are still kept can be published"
        )
    channel_id = body.channel_id or job.channel_profile_id
    if channel_id is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "give channel_id: the job was not made for a channel"
        )
    if job.channel_profile_id is not None and channel_id != job.channel_profile_id:
        # The job's script, voice and disclosures came from its own channel; do not send it somewhere else by mistake.
        raise HTTPException(status.HTTP_409_CONFLICT, "this job was made for a different channel")
    profile = channels.owned(db, tenant_id, channel_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
    directory = job_dir(get_settings().data_dir, tenant_id, job.id)
    video = directory / VIDEO_FILE
    if not video.is_file():
        raise HTTPException(status.HTTP_409_CONFLICT, f"the job's {VIDEO_FILE} is not on this server")
    if body.publish_at is not None and body.next_slot:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give publish_at or next_slot, not both")
    config = ChannelConfig.model_validate(channels.current_version(db, profile).config)
    found = _job_metadata(directory)
    publish_at = body.publish_at
    try:
        if body.next_slot:
            publish_at = publications.next_slots(config, publications.utcnow())[0]
        meta = publications.default_metadata(
            config,
            body.title or str(found.get("title") or job.topic)[:100],
            body.description if body.description is not None else publish_description(found),
            body.tags if body.tags is not None else _hashtags(found),
        )
        meta = publications.Metadata.model_validate({**meta.model_dump(), "privacy": body.privacy})
        pub = publications.create(
            db, profile, video, meta, job_id=job.id, publish_at=publish_at, platform=body.platform
        )
        db.commit()
    except publications.DuplicateIntent as exc:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"detail": str(exc), "existing_id": str(exc.existing_id)}
        ) from exc
    except (publications.PublicationError, ValueError) as exc:
        db.rollback()
        raise _refused(exc) from exc
    audit("publication.created", publication_id=str(pub.id), channel_id=str(profile.id))
    return _out(pub)


@router.get("/v1/publications", response_model=list[PublicationOut])
def list_publications(
    tenant_id: TenantId,
    db: DbSession,
    channel_id: uuid.UUID | None = None,
    state: PublicationState | None = None,
    platform: Literal["youtube", "tiktok", "instagram", "x", "linkedin"] | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[PublicationOut]:
    q = select(Publication).where(Publication.tenant_id == tenant_id)
    if channel_id is not None:
        q = q.where(Publication.channel_profile_id == channel_id)
    if state is not None:
        q = q.where(Publication.state == state)
    if platform is not None:
        q = q.where(Publication.platform == platform)
    rows = db.execute(q.order_by(Publication.created_at.desc()).limit(limit)).scalars()
    return [_out(p) for p in rows]


@router.get("/v1/publications/{pub_id}", response_model=PublicationOut)
def get_publication(pub_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    return _out(_owned(db, tenant_id, pub_id, lock=False))


@router.patch("/v1/publications/{pub_id}", response_model=PublicationOut)
def patch_publication(pub_id: uuid.UUID, body: PublicationPatch, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    pub = _owned(db, tenant_id, pub_id)
    fields = body.model_fields_set - {"publish_at"}
    metadata = None
    if fields:
        current = publications.metadata_of(pub).model_dump()
        try:
            metadata = publications.Metadata.model_validate({**current, **body.model_dump(include=fields)})
        except ValueError as exc:
            raise _refused(exc) from exc
    try:
        material = publications.edit(
            pub, metadata=metadata, publish_at=body.publish_at, set_publish_at="publish_at" in body.model_fields_set
        )
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    db.commit()
    audit("publication.edited", publication_id=str(pub.id), material=material, version=pub.metadata_version)
    return _out(pub)


@router.post("/v1/publications/{pub_id}/submit", response_model=PublicationOut)
def submit_publication(pub_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    pub = _owned(db, tenant_id, pub_id)
    try:
        publications.submit(pub)
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    db.commit()
    audit("publication.submitted", publication_id=str(pub.id))
    return _out(pub)


@router.post("/v1/publications/{pub_id}/approve", response_model=PublicationOut)
def approve_publication(pub_id: uuid.UUID, body: Approval, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    pub = _owned(db, tenant_id, pub_id)
    try:
        publications.approve(pub, body.metadata_version, body.artifact_sha256)
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    db.commit()
    audit("publication.approved", publication_id=str(pub.id), version=pub.metadata_version)
    return _out(pub)


@router.post("/v1/publications/{pub_id}/cancel")
def cancel_publication(pub_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    pub = _owned(db, tenant_id, pub_id)
    try:
        note = publications.cancel(pub)
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    db.commit()
    audit("publication.canceled", publication_id=str(pub.id))
    return {"publication": _out(pub).model_dump(mode="json"), "note": note}


def _probe(uri: str, size: int):
    """YouTube's answer about a saved session. A module attribute so tests replace the network call."""
    from video_studio.youtube import probe_session

    return probe_session(uri, size)


@router.post("/v1/publications/{pub_id}/reconcile", response_model=PublicationOut)
def reconcile_publication(pub_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    from video_studio.youtube import PublishError

    pub = _owned(db, tenant_id, pub_id)
    try:
        publications.reconcile(pub, get_settings().signing_secret, probe=_probe)
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    except PublishError as exc:
        db.rollback()
        log.warning("could not ask YouTube about publication %s: %s", pub_id, exc)  # YouTube's text stays here
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "could not ask YouTube about the upload; retry later") from exc
    db.commit()
    audit("publication.reconciled", publication_id=str(pub.id), state=pub.state.value)
    return _out(pub)


@router.post("/v1/publications/{pub_id}/resolve", response_model=PublicationOut)
def resolve_publication(pub_id: uuid.UUID, body: Resolution, tenant_id: TenantId, db: DbSession) -> PublicationOut:
    pub = _owned(db, tenant_id, pub_id)
    try:
        publications.resolve(pub, video_id=body.video_id, confirmed_absent=body.confirmed_absent)
    except publications.PublicationError as exc:
        db.rollback()
        raise _conflict(exc) from exc
    db.commit()
    audit("publication.resolved", publication_id=str(pub.id), state=pub.state.value)
    return _out(pub)
