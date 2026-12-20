"""Partner issues a three-hour capability. A signed-in recipient confirms a private, single-file import."""

import hashlib
import secrets
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, select

from video_studio import tenant_secrets
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import StudioPartnerHandoff, Tenant, utcnow
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses
from video_studio.descript_jobs import get_import_job
from video_studio.ingest import clean_filename
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.studio.import_source import public_text
from video_studio.studio.partner_hosts import allows_source
from video_studio.studio_api import ImportBody, submit_import

router = APIRouter(route_class=DescriptRoute)
browser_router = APIRouter(route_class=DescriptRoute)
_MEDIA = {".flac", ".wav", ".mp3", ".m4a", ".mp4", ".mov"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Offset(_Strict):
    seconds: float = Field(strict=True, allow_inf_nan=False)


class Source(_Strict):
    uri: str = Field(min_length=12, max_length=2048)
    name: OptionalField[str] = Field(default_factory=lambda: None, min_length=1, max_length=200)
    start_offset: OptionalField[Offset] = Field(default_factory=lambda: None)


class ProjectSchema(_Strict):
    schema_version: Literal["1.0.0"]
    files: list[Source] = Field(min_length=1, max_length=1)


class PartnerRequest(_Strict):
    partner_drive_id: UUID
    project_schema: ProjectSchema


class ImportLink(BaseModel):
    url: str


class LinkToken(_Strict):
    nonce: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", max_length=43)


class Confirmation(LinkToken):
    drive_id: UUID
    folder: str = Field(default="/", max_length=200)


class Preview(BaseModel):
    name: str
    drive_id: UUID
    drive_name: str


class Receipt(BaseModel):
    project_id: UUID


def _digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("ascii")).hexdigest()


def _native_source(item: Source) -> ImportBody:
    if item.start_offset and item.start_offset.seconds != 0:
        raise HTTPException(400, "Only a file starting at zero is supported.")
    if item.name and (
        not item.name.isprintable() or clean_filename(item.name) != item.name or public_text(item.name, "") != item.name
    ):
        raise HTTPException(400, "Use a plain file name.")
    # A signed URI may contain credentials in path components. Display only the supplied name or a generic name.
    extension = PurePosixPath(urlsplit(item.uri).path).suffix.lower()
    supplied = PurePosixPath(item.name).suffix.lower() if item.name else ""
    if supplied in _MEDIA:
        extension = supplied
    if extension not in _MEDIA:
        raise HTTPException(400, "Provide WAV, MP3, FLAC, AAC in M4A, MP4 or MOV media.")
    filename = item.name if supplied == extension else (item.name or "Recording") + extension
    try:
        return ImportBody(url=item.uri, filename=filename, name=item.name or "Recording")
    except ValidationError:
        raise HTTPException(400, "Invalid source or file name.") from None


@router.post(
    "/edit_in_descript/schema",
    status_code=201,
    operation_id="postEditInDescriptSchema",
    responses=error_responses(400, 403),
)
def issue(body: PartnerRequest, tenant_id: TenantId, db: DbSession, response: Response) -> ImportLink:
    """Issue a new single-use link for one media file. This call creates no project or job."""
    settings = get_settings()
    if tenant_id != body.partner_drive_id or not settings.descript_partner_hosts.get(tenant_id):
        raise HTTPException(403, "This drive has no partner import permission.")
    item = body.project_schema.files[0]
    if not allows_source(tenant_id, item.uri):
        raise HTTPException(400, "Use an approved HTTPS media host.")
    native = _native_source(item)
    try:
        netguard.require_public_https(item.uri)
    except ProviderError:
        raise HTTPException(400, "The source must be reachable on a public HTTPS host.") from None
    now = utcnow()
    nonce = secrets.token_urlsafe(32)
    db.execute(delete(StudioPartnerHandoff).where(StudioPartnerHandoff.expires_at <= now))
    db.add(
        StudioPartnerHandoff(
            token_hash=_digest(nonce),
            partner_id=tenant_id,
            expires_at=now + timedelta(hours=3),
            sealed_source=tenant_secrets.seal(settings.signing_secret, tenant_id, native.model_dump_json()),
        )
    )
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return ImportLink(url=f"{settings.web_origin}/partner-import#partner_import={nonce}")


def _lookup(db, nonce: str, *, lock: bool = False):
    query = select(StudioPartnerHandoff).where(StudioPartnerHandoff.token_hash == _digest(nonce))
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None or row.expires_at <= utcnow():
        raise HTTPException(404, "This import link is unavailable.")
    native = ImportBody.model_validate_json(
        tenant_secrets.open_(get_settings().signing_secret, row.partner_id, row.sealed_source)
    )
    if not allows_source(row.partner_id, native.url):
        raise HTTPException(404, "This import link is unavailable.")
    return row, native


@browser_router.post("/preview", include_in_schema=False)
def preview(body: LinkToken, tenant_id: TenantId, db: DbSession, response: Response) -> Preview:
    _, native = _lookup(db, body.nonce)
    response.headers["Cache-Control"] = "no-store"
    return Preview(name=native.name, drive_id=tenant_id, drive_name=db.get_one(Tenant, tenant_id).name)


@browser_router.post("/import", status_code=201, include_in_schema=False)
def redeem(body: Confirmation, tenant_id: TenantId, db: DbSession, response: Response) -> Receipt:
    if body.drive_id != tenant_id:
        raise HTTPException(409, "Your workspace changed. Reload the import link.")
    row, native = _lookup(db, body.nonce, lock=True)
    try:
        native = ImportBody(**{**native.model_dump(), "folder": body.folder})
    except ValidationError:
        raise HTTPException(400, "Invalid project folder.") from None
    # The native queue commits the deletion, recipient reservation and import job in one transaction.
    db.delete(row)
    db.flush()
    try:
        job = submit_import(native, tenant_id, db, None, transcribe=True, partner_id=row.partner_id)
    except HTTPException as exc:
        if exc.status_code == 422:
            raise HTTPException(400, "The media source is unavailable.") from None
        raise
    response.headers["Cache-Control"] = "no-store"
    return Receipt(project_id=get_import_job(job.id, tenant_id, db).project_id)
