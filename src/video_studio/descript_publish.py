"""A publication pins a verified completed render, its edited VTT and its original duration."""

import hashlib
import hmac
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from video_studio import objectstore, storage
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, utcnow
from video_studio.descript_http import DescriptRoute, error_responses
from video_studio.descript_publish_model import PublishedPage, PublishedRevision
from video_studio.studio import transcript
from video_studio.studio_api import owned_project

router = APIRouter(route_class=DescriptRoute)
_MAX_LINK_SECONDS = 900
_MAX_VTT_BYTES = 16 * 1024 * 1024
_FILES = {"video": "output.mp4", "audio": "output.m4a"}


class PrivatePublish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    render_job_id: UUID


class PageReceipt(BaseModel):
    slug: str
    share_url: str


class MetadataDetails(BaseModel):
    title: str
    duration_seconds: float
    duration_formatted: str
    published_at: datetime


class PublishedMetadata(BaseModel):
    download_url: str
    download_url_expires_at: datetime
    project_id: UUID
    publish_type: Literal["audio", "video"]
    privacy: Literal["private", "public", "unlisted"]
    metadata: MetadataDetails
    subtitles: str


def retains_render(db: Session, tenant_id: UUID, job_id: UUID) -> bool:
    """The caller locks this job against concurrent publication or purge."""
    return (
        db.scalar(
            select(PublishedRevision.job_id)
            .join(PublishedPage, PublishedPage.id == PublishedRevision.page_id)
            .join(StudioProject, StudioProject.id == PublishedPage.project_id)
            .where(
                PublishedRevision.job_id == job_id,
                StudioProject.tenant_id == tenant_id,
                StudioProject.deleted_at.is_(None),
                or_(PublishedPage.current_job_id == job_id, PublishedRevision.retain_until > utcnow()),
            )
        )
        is not None
    )


def _artifact(job: Job, name: str, scratch: Path) -> Path | None:
    settings = get_settings()
    if settings.storage_backend == "s3":
        store = objectstore.from_settings(settings)
        key = objectstore.object_key(job.tenant_id, job.id, name)
        if not store.exists(key):
            return None
        path = scratch / name
        store.get_file(key, path)
    else:
        path = storage.job_dir(settings.data_dir, job.tenant_id, job.id) / name
    return path if path.is_file() and not path.is_symlink() else None


def _verified_file(job: Job, name: str, expected: str, scratch: Path) -> Path:
    path = _artifact(job, name, scratch)
    if path is None or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise HTTPException(409, "The verified render is unavailable.")
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise HTTPException(409, "The saved render has changed.")
    return path


def _vtt(job: Job, scratch: Path) -> str:
    path = _artifact(job, "transcript.vtt", scratch)
    if path is None and (job.result or {}).get("words") == 0:
        return transcript.to_vtt([])
    if path is None or path.stat().st_size > _MAX_VTT_BYTES:
        raise HTTPException(409, "The render's subtitles are unavailable.")
    try:
        vtt = path.read_text(encoding="utf-8")
    except UnicodeError:
        raise HTTPException(409, "The render's subtitles are invalid.") from None
    if not vtt.startswith("WEBVTT\n"):
        raise HTTPException(409, "The render's subtitles are invalid.")
    return vtt


def _receipt(page: PublishedPage) -> PageReceipt:
    return PageReceipt(slug=page.id.hex, share_url=f"{get_settings().web_origin}/published/{page.id.hex}")


class SharingWithdrawn(Exception):
    """The owner withdrew link access after this worker was admitted."""


def pin_render(db: Session, project: StudioProject, job: Job, *, historical: bool = False) -> PublishedPage:
    """Caller holds the project and job locks. Every public value comes from these immutable render artifacts."""
    result = job.result or {}
    if job.tenant_id != project.tenant_id or (job.options or {}).get("project_id") != str(project.id):
        raise HTTPException(404, "Render not found.")
    if (
        job.status != JobStatus.SUCCEEDED
        or job.purged_at
        or job.kind not in {"studio_render", "studio_publish"}
        or result.get("project_id") != str(project.id)
    ):
        raise HTTPException(409, "Publishing requires a finished Studio render.")
    media = next((kind for kind, name in _FILES.items() if name == result.get("file")), None)
    duration = result.get("duration_ms")
    if media is None or type(duration) is not int or duration <= 0:
        raise HTTPException(409, "The render is missing media facts.")
    page = db.scalar(
        select(PublishedPage).where(PublishedPage.project_id == project.id, PublishedPage.media_type == media)
    )
    visibility = (job.options.get("_publish_request") or {}).get("access_level", "private") if historical else "private"
    if visibility not in {"private", "unlisted", "public"}:
        raise HTTPException(403, "Unsupported publication access level.")
    superseded = False
    if page is not None:
        if page.current_job_id == job.id:
            if not historical:
                page.access_level, page.sharing_revoked_at = "private", utcnow()
            return page
        prior = db.get_one(Job, page.current_job_id)
        superseded = (prior.created_at, prior.id) > (job.created_at, job.id)
        if superseded and not historical:
            raise HTTPException(409, "A newer render is already published.")
    if (
        not superseded
        and visibility != "private"
        and page
        and page.sharing_revoked_at
        and job.created_at <= page.sharing_revoked_at
    ):
        raise SharingWithdrawn
    digest = result.get("sha256")
    if not isinstance(digest, str):
        raise HTTPException(409, "The render has no verified digest.")
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        _verified_file(job, _FILES[media], digest, scratch)
        vtt = _vtt(job, scratch)
    now = utcnow()
    if page is None:
        page = PublishedPage(project_id=project.id, media_type=media, current_job_id=job.id)
        db.add(page)
        db.flush()
    elif not superseded:
        db.get_one(PublishedRevision, page.current_job_id).retain_until = now + timedelta(seconds=_MAX_LINK_SECONDS)
        page.current_job_id = job.id
    if not superseded:
        page.access_level = visibility
        if not historical:
            page.sharing_revoked_at = now
    db.add(
        PublishedRevision(
            job_id=job.id,
            page_id=page.id,
            title=job.topic,
            subtitles=vtt,
            duration_ms=duration,
            sha256=digest,
            published_at=now,
            retain_until=now + timedelta(seconds=_MAX_LINK_SECONDS) if superseded else None,
        )
    )
    db.flush()
    return page


@router.post("/v1/studio/projects/{project_id}/private-publications", status_code=201)
def publish_finished(project_id: UUID, body: PrivatePublish, tenant_id: TenantId, db: DbSession) -> PageReceipt:
    project = owned_project(db, tenant_id, project_id, lock=True)
    job = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.id == body.render_job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "Render not found.")
    page = pin_render(db, project, job)
    db.commit()
    return _receipt(page)


def _page(db: Session, slug: str, tenant_id: UUID | None = None, *, allow_shared: bool = True):
    if not re.fullmatch(r"[a-f0-9]{32}", slug):
        raise HTTPException(404, "Published project not found.")
    visible = PublishedPage.access_level.in_(("unlisted", "public"))
    if tenant_id is not None:
        owned = StudioProject.tenant_id == tenant_id
        visible = or_(owned, visible) if allow_shared else owned
    page = db.execute(
        select(PublishedPage, StudioProject.tenant_id)
        .join(StudioProject, StudioProject.id == PublishedPage.project_id)
        .where(PublishedPage.id == UUID(slug), visible, StudioProject.deleted_at.is_(None))
    ).one_or_none()
    if page is None:
        raise HTTPException(404, "Published project not found.")
    return page


def _signing_key(page: PublishedPage, *, shared: bool = False) -> str:
    secret = get_settings().signing_secret
    if not secret:
        raise HTTPException(503, "Publication downloads are unavailable.")
    if shared:
        domain = b"studio shared publication v1\x00" + page.id.bytes + page.current_job_id.bytes
        return hmac.digest(secret.encode(), domain, "sha256").hex()
    # Native media tokens are unauthenticated capabilities. Keep private page tokens in a distinct signature domain.
    return hmac.digest(secret.encode(), b"studio private publication v1\x00" + page.id.bytes, "sha256").hex()


def _playback_revision(page: PublishedPage) -> str:
    # Owners already receive their render ID inside private tickets. Anonymous viewers receive only
    # a revision marker, never a render ID or a signing key. The marker grants no access by itself.
    if page.access_level == "private":
        return page.current_job_id.hex
    return hmac.digest(_signing_key(page, shared=True).encode(), b"studio playback revision v1", "sha256").hex()


def _signed_ticket(page: PublishedPage, sid: UUID, tenant_id: UUID, *, shared: bool, until: datetime | None = None):
    settings = get_settings()
    now = utcnow()
    ttl = min(settings.signed_url_ttl_s, _MAX_LINK_SECONDS)
    if until is not None:
        ttl = min(ttl, int(until.timestamp()) - int(now.timestamp()))
        if ttl <= 0:
            return None, None
    if ttl <= 0:
        raise HTTPException(503, "Private downloads are unavailable.")
    token = storage.sign(
        _signing_key(page, shared=shared),
        page.id if shared else tenant_id,
        page.id if shared else sid,
        _FILES[page.media_type],
        ttl,
        now=now.timestamp(),
    )
    return token, datetime.fromtimestamp(int(now.timestamp() + ttl), UTC)


def signed_media(page: PublishedPage, sid: UUID, tenant_id: UUID, *, until: datetime | None = None):
    shared = sid == page.current_job_id and page.access_level in {"public", "unlisted"}
    token, expires = _signed_ticket(page, sid, tenant_id, shared=shared, until=until)
    if token is None:
        return None, None
    scope = "shared" if shared else "published"
    return f"{get_settings().public_base_url}/v1/studio/{scope}/{page.id.hex}/media/{token}", expires


@router.get(
    "/v1/descript/published_projects/{publishedProjectSlug}",
    operation_id="getPublishedProjectMetadata",
    responses=error_responses(403, 404, 409),
)
def metadata(publishedProjectSlug: str, tenant_id: TenantId, db: DbSession, response: Response) -> PublishedMetadata:
    page, owner = _page(db, publishedProjectSlug, tenant_id)
    revision = db.get_one(PublishedRevision, page.current_job_id)
    url, expires = signed_media(page, revision.job_id, owner)
    seconds = revision.duration_ms // 1000
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Studio-Playback-Revision"] = _playback_revision(page)
    return PublishedMetadata(
        download_url=url,
        download_url_expires_at=expires,
        project_id=page.project_id,
        publish_type=page.media_type,
        privacy=page.access_level,
        metadata=MetadataDetails(
            title=revision.title,
            duration_seconds=revision.duration_ms / 1000,
            duration_formatted=f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}",
            published_at=revision.published_at,
        ),
        subtitles=revision.subtitles,
    )


@router.get("/v1/studio/published/{slug}/media/{token}", include_in_schema=False)
def media(slug: str, token: str, tenant_id: TenantId, db: DbSession, captions: bool = False):
    page, owner = _page(db, slug, tenant_id, allow_shared=False)
    return _serve_media(db, page, owner, token, captions, shared=False)


def _serve_media(db, page, tenant_id, token, captions, *, shared):
    try:
        owner, job_id, filename = storage.verify(_signing_key(page, shared=shared), token)
    except (storage.SigningError, ValueError, KeyError):
        raise HTTPException(403, "Invalid or expired download.") from None
    if shared:
        if owner != page.id or job_id != page.id:
            raise HTTPException(403, "Invalid shared download.")
        owner, job_id = tenant_id, page.current_job_id
    if owner != tenant_id or filename != _FILES[page.media_type]:
        raise HTTPException(403, "Invalid private download.")
    revision = db.scalar(
        select(PublishedRevision).where(PublishedRevision.page_id == page.id, PublishedRevision.job_id == job_id)
    )
    job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id))
    if revision is None or job is None or job.status != JobStatus.SUCCEEDED or job.purged_at:
        raise HTTPException(404, "Published render not found.")
    headers = {
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
    }
    if captions:
        return Response(revision.subtitles, media_type="text/vtt", headers=headers)
    tmp = tempfile.TemporaryDirectory()
    try:
        path = _verified_file(job, filename, revision.sha256, Path(tmp.name))
        return FileResponse(
            path,
            media_type=storage.DOWNLOADABLE[filename],
            filename=filename,
            content_disposition_type="inline",
            headers=headers,
            background=BackgroundTask(tmp.cleanup),
        )
    except BaseException:
        tmp.cleanup()
        raise


class SharedPlayback(BaseModel):
    title: str
    duration_formatted: str
    privacy: Literal["unlisted", "public"]
    publish_type: Literal["audio", "video"]
    download_url: str


@router.get("/v1/studio/shared/{slug}")
def shared_view(slug: str, db: DbSession, response: Response) -> SharedPlayback:
    page, owner = _page(db, slug)
    revision = db.get_one(PublishedRevision, page.current_job_id)
    url, _ = signed_media(page, revision.job_id, owner)
    seconds = revision.duration_ms // 1000
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["X-Studio-Playback-Revision"] = _playback_revision(page)
    return SharedPlayback(
        title=revision.title,
        duration_formatted=f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}",
        privacy=page.access_level,
        publish_type=page.media_type,
        download_url=url,
    )


@router.get("/v1/studio/shared/{slug}/media/{token}", include_in_schema=False)
def shared_media(slug: str, token: str, db: DbSession, captions: bool = False):
    page, owner = _page(db, slug)
    return _serve_media(db, page, owner, token, captions, shared=True)


@router.get("/v1/studio/shared/{slug}/playback/{revision}", include_in_schema=False)
def shared_playback(slug: str, revision: str, db: DbSession, captions: bool = False):
    page, owner = _page(db, slug)
    if not re.fullmatch(r"[a-f0-9]{64}", revision) or not hmac.compare_digest(_playback_revision(page), revision):
        raise HTTPException(403, "This published revision is no longer shared.")
    token, _ = _signed_ticket(page, page.current_job_id, owner, shared=True)
    return _serve_media(db, page, owner, token, captions, shared=True)


@router.get("/v1/studio/published/{slug}/playback/{revision}", include_in_schema=False)
def private_playback(slug: str, revision: str, tenant_id: TenantId, db: DbSession, captions: bool = False):
    page, owner = _page(db, slug, tenant_id, allow_shared=False)
    if not re.fullmatch(r"[a-f0-9]{32}", revision):
        raise HTTPException(404, "Published revision not found.")
    pinned = db.get(PublishedRevision, UUID(hex=revision))
    if pinned is None or pinned.page_id != page.id:
        raise HTTPException(404, "Published revision not found.")
    if pinned.job_id == page.current_job_id and page.access_level != "private":
        raise HTTPException(403, "This publication is no longer private.")
    if pinned.job_id != page.current_job_id and pinned.retain_until is None:
        raise HTTPException(410, "The publication download has expired.")
    token, _ = _signed_ticket(page, pinned.job_id, owner, shared=False, until=pinned.retain_until)
    if token is None:
        raise HTTPException(410, "The publication download has expired.")
    return _serve_media(db, page, owner, token, captions, shared=False)
