"""Google Drive watched-folder automation HTTP API (VS-09-004).

Routes (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  POST   /v1/gdrive/oauth/authorize-url       Build a PKCE S256 Google OAuth URL locked to `drive.file`
  POST   /v1/gdrive/connections               Save a tenant-supplied OAuth connection (`drive.file` only)
  GET    /v1/gdrive/connections               List this tenant's Drive connections (no tokens)
  GET    /v1/gdrive/connections/{connection_id}  Inspect one owned connection (404 across tenants)
  PATCH  /v1/gdrive/connections/{connection_id}  Rotate tokens and re-verify `drive.file` scope
  DELETE /v1/gdrive/connections/{connection_id}  Delete connection and cascading watches
  POST   /v1/gdrive/watches                   Create a watched input/output folder pair
  GET    /v1/gdrive/watches                   List this tenant's folder watches
  GET    /v1/gdrive/watches/{watch_id}        Inspect one owned folder watch
  PATCH  /v1/gdrive/watches/{watch_id}        Update name, template, voice, clips_count, or paused state
  DELETE /v1/gdrive/watches/{watch_id}        Delete a folder watch
  POST   /v1/gdrive/watches/{watch_id}/sync   Poll input folder, validate/catalog media, and queue jobs
  GET    /v1/gdrive/items                     List sync items for this tenant (optional `watch_id`)
  GET    /v1/gdrive/items/{item_id}           Inspect one sync item
  POST   /v1/gdrive/items/{item_id}/writeback Upload a succeeded job's outputs to `output_folder_id` (explicit approval)
"""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from video_studio import gdrive_automation as ga
from video_studio import ingest, storage
from video_studio import media_library as ml
from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import Job, JobStatus, Tenant, Upload, UploadStatus, utcnow
from video_studio.objectstore import ObjectStore, from_settings
from video_studio.observability import audit
from video_studio.usage import plan_for

router = APIRouter()


class DriveAuthorizeUrlIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=256)
    redirect_uri: str = Field(min_length=8, max_length=2048)
    state: str = Field(min_length=4, max_length=256)
    code_challenge: str = Field(min_length=8, max_length=128)
    scopes: list[str] = Field(default_factory=lambda: [ga.ALLOWED_DRIVE_SCOPE])
    access_type: str = Field(default="offline", max_length=16)
    prompt: str = Field(default="consent", max_length=32)


class DriveAuthorizeUrlOut(BaseModel):
    authorize_url: str
    scopes: list[str]


class DriveConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # No min_length/max_length on tokens so 422 errors never echo secret values.
    access_token: str = Field(default="", repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    granted_scopes: list[str] = Field(default_factory=lambda: [ga.ALLOWED_DRIVE_SCOPE])
    account_email: str | None = Field(default=None, max_length=254)
    connection_id: str | None = Field(default=None, max_length=128)
    verify_remote_scopes: bool = False


class DriveConnectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str = Field(default="", repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    granted_scopes: list[str] = Field(default_factory=lambda: [ga.ALLOWED_DRIVE_SCOPE])
    verify_remote_scopes: bool = False


class DriveConnectionOut(BaseModel):
    connection_id: str
    tenant_id: str
    account_email: str | None
    granted_scopes: list[str]
    has_refresh_token: bool
    created_at: str
    updated_at: str


class DriveConnectionDeleteOut(BaseModel):
    deleted: bool
    connection_id: str


class DriveWatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(min_length=3, max_length=128)
    name: str = Field(default="Drive Watch", min_length=1, max_length=120)
    input_folder_id: str = Field(min_length=3, max_length=128)
    output_folder_id: str = Field(min_length=3, max_length=128)
    template: str = Field(default="bold", min_length=1, max_length=64)
    voice: str | None = Field(default=None, max_length=128)
    clips_count: int = Field(default=3, ge=1, le=10)


class DriveWatchUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    template: str | None = Field(default=None, min_length=1, max_length=64)
    voice: str | None = Field(default=None, max_length=128)
    clear_voice: bool = False
    clips_count: int | None = Field(default=None, ge=1, le=10)
    paused: bool | None = None


class DriveWatchOut(BaseModel):
    watch_id: str
    tenant_id: str
    connection_id: str
    name: str
    input_folder_id: str
    output_folder_id: str
    template: str
    voice: str | None
    clips_count: int
    plan_name: str
    paused: bool
    last_polled_at: str | None
    created_at: str
    updated_at: str


class DriveWatchDeleteOut(BaseModel):
    deleted: bool
    watch_id: str


class DriveSyncRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verify_remote_scopes: bool = False
    rights_attested: bool = True
    license_basis: ml.LicenseBasis = "customer-owned"
    attested_by: str | None = Field(default=None, max_length=128)


class DriveWatchCycleOut(BaseModel):
    watch_id: str
    skipped_paused: bool
    discovered_count: int
    downloaded_count: int
    jobs_created_count: int
    duplicates_skipped: int
    failed_count: int
    created_job_ids: list[str]


class DriveSyncItemOut(BaseModel):
    item_id: str
    tenant_id: str
    watch_id: str
    drive_file_id: str
    drive_file_name: str
    mime_type: str
    content_fingerprint: str
    source_size_bytes: int | None
    source_md5: str | None
    source_sha256: str | None
    state: str
    job_id: str | None
    output_drive_file_id: str | None
    caption_drive_file_id: str | None
    manifest_drive_file_id: str | None
    output_sha256: str | None
    error_message: str | None
    created_at: str
    updated_at: str


class DriveWritebackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: bool = Field(
        default=False,
        description="Explicit approval required before uploading outputs to Google Drive.",
    )
    include_captions: bool = True
    include_manifest_json: bool = False
    verify_remote_scopes: bool = False


class DriveWritebackOut(BaseModel):
    item_id: str
    watch_id: str
    job_id: str
    output_drive_file_id: str
    caption_drive_file_id: str | None
    manifest_drive_file_id: str | None
    output_sha256: str
    web_view_link: str | None


def _store(settings: Settings | None = None) -> ga.DriveFolderAutomationStore:
    cfg = settings or get_settings()
    return ga.DriveFolderAutomationStore(
        cfg.data_dir / "gdrive_automation.sqlite3",
        staging_root=cfg.data_dir / "gdrive_staging",
        signing_secret=cfg.signing_secret,
    )


def _drive_client() -> ga.GoogleDriveFileClient:
    """Factory for GoogleDriveFileClient; monkeypatched in tests with a MockTransport."""
    return ga.GoogleDriveFileClient()


def _object_store(settings: Settings) -> ObjectStore | None:
    if settings.storage_backend == "s3":
        return from_settings(settings)
    return None


def _raise_drive_error(exc: ga.DriveAutomationError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=ga.scrub_drive_secrets(str(exc))) from exc


def _resolve_attested_by(request: Request, tenant_id: uuid.UUID, raw: str | None) -> str:
    if raw is not None and raw.strip():
        return raw.strip()
    api_key_id = getattr(getattr(request, "state", None), "api_key_id", None)
    if api_key_id is not None:
        return f"api-key:{api_key_id}"
    user_id = getattr(getattr(request, "state", None), "user_id", None)
    if user_id is not None:
        return f"user:{user_id}"
    return f"tenant:{tenant_id}"


def _tenant_plan_name(db: DbSession, tenant_id: uuid.UUID) -> str:
    tenant = db.get(Tenant, tenant_id)
    plan = plan_for(tenant)
    return plan.name


def _connection_out(rec: ga.DriveConnectionRecord) -> DriveConnectionOut:
    return DriveConnectionOut.model_validate(rec.to_public_dict())


def _watch_out(watch: ga.DriveFolderWatch) -> DriveWatchOut:
    return DriveWatchOut.model_validate(watch.to_public_dict())


def _item_out(item: ga.DriveSyncItem) -> DriveSyncItemOut:
    return DriveSyncItemOut.model_validate(item.to_public_dict())


def _cycle_out(summary: ga.DriveWatchCycleSummary) -> DriveWatchCycleOut:
    return DriveWatchCycleOut.model_validate(summary.to_public_dict())


def _writeback_out(res: ga.DriveWritebackResult) -> DriveWritebackOut:
    return DriveWritebackOut.model_validate(res.to_public_dict())


@router.post("/v1/gdrive/oauth/authorize-url", response_model=DriveAuthorizeUrlOut)
def build_authorize_url(body: DriveAuthorizeUrlIn, tenant_id: TenantId) -> DriveAuthorizeUrlOut:
    try:
        scopes = ga.validate_drive_scopes(body.scopes)
        url = ga.build_drive_oauth_authorize_url(
            client_id=body.client_id,
            redirect_uri=body.redirect_uri,
            state=body.state,
            code_challenge=body.code_challenge,
            scopes=scopes,
            access_type=body.access_type,
            prompt=body.prompt,
        )
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return DriveAuthorizeUrlOut(authorize_url=url, scopes=list(scopes))


@router.post(
    "/v1/gdrive/connections",
    status_code=status.HTTP_201_CREATED,
    response_model=DriveConnectionOut,
)
async def create_connection(body: DriveConnectionCreate, tenant_id: TenantId) -> DriveConnectionOut:
    settings = get_settings()

    def _save() -> ga.DriveConnectionRecord:
        scopes = ga.validate_drive_scopes(body.granted_scopes)
        if body.verify_remote_scopes:
            scopes = _drive_client().verify_remote_token_scopes(body.access_token)
        return _store(settings).save_connection(
            tenant_id=str(tenant_id),
            access_token=body.access_token,
            refresh_token=body.refresh_token,
            granted_scopes=scopes,
            account_email=body.account_email,
            connection_id=body.connection_id,
        )

    try:
        rec = await run_in_threadpool(_save)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit("gdrive.connection_saved", connection_id=rec.connection_id, scopes=list(rec.granted_scopes))
    return _connection_out(rec)


@router.get("/v1/gdrive/connections", response_model=list[DriveConnectionOut])
async def list_connections(tenant_id: TenantId) -> list[DriveConnectionOut]:
    settings = get_settings()
    try:
        rows = await run_in_threadpool(_store(settings).list_connections, str(tenant_id))
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return [_connection_out(r) for r in rows]


@router.get("/v1/gdrive/connections/{connection_id}", response_model=DriveConnectionOut)
async def get_connection(connection_id: str, tenant_id: TenantId) -> DriveConnectionOut:
    settings = get_settings()
    try:
        rec = await run_in_threadpool(_store(settings).get_connection, str(tenant_id), connection_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return _connection_out(rec)


@router.patch("/v1/gdrive/connections/{connection_id}", response_model=DriveConnectionOut)
async def update_connection(
    connection_id: str,
    body: DriveConnectionUpdate,
    tenant_id: TenantId,
) -> DriveConnectionOut:
    settings = get_settings()

    def _update() -> ga.DriveConnectionRecord:
        scopes = ga.validate_drive_scopes(body.granted_scopes)
        if body.verify_remote_scopes:
            scopes = _drive_client().verify_remote_token_scopes(body.access_token)
        return _store(settings).update_connection_tokens(
            str(tenant_id),
            connection_id,
            access_token=body.access_token,
            refresh_token=body.refresh_token,
            granted_scopes=scopes,
        )

    try:
        rec = await run_in_threadpool(_update)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit("gdrive.connection_updated", connection_id=rec.connection_id)
    return _connection_out(rec)


@router.delete("/v1/gdrive/connections/{connection_id}", response_model=DriveConnectionDeleteOut)
async def delete_connection(connection_id: str, tenant_id: TenantId) -> DriveConnectionDeleteOut:
    settings = get_settings()
    try:
        await run_in_threadpool(_store(settings).delete_connection, str(tenant_id), connection_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit("gdrive.connection_deleted", connection_id=connection_id)
    return DriveConnectionDeleteOut(deleted=True, connection_id=connection_id)


@router.post("/v1/gdrive/watches", status_code=status.HTTP_201_CREATED, response_model=DriveWatchOut)
async def create_watch(body: DriveWatchCreate, tenant_id: TenantId, db: DbSession) -> DriveWatchOut:
    settings = get_settings()
    plan_name = _tenant_plan_name(db, tenant_id)
    try:
        watch = await run_in_threadpool(
            _store(settings).create_watch,
            tenant_id=str(tenant_id),
            connection_id=body.connection_id,
            input_folder_id=body.input_folder_id,
            output_folder_id=body.output_folder_id,
            template=body.template,
            voice=body.voice,
            clips_count=body.clips_count,
            plan_name=plan_name,
            name=body.name,
        )
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit(
        "gdrive.watch_created",
        watch_id=watch.watch_id,
        connection_id=watch.connection_id,
        input_folder_id=watch.input_folder_id,
        output_folder_id=watch.output_folder_id,
    )
    return _watch_out(watch)


@router.get("/v1/gdrive/watches", response_model=list[DriveWatchOut])
async def list_watches(tenant_id: TenantId) -> list[DriveWatchOut]:
    settings = get_settings()
    try:
        rows = await run_in_threadpool(_store(settings).list_watches, str(tenant_id))
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return [_watch_out(r) for r in rows]


@router.get("/v1/gdrive/watches/{watch_id}", response_model=DriveWatchOut)
async def get_watch(watch_id: str, tenant_id: TenantId) -> DriveWatchOut:
    settings = get_settings()
    try:
        watch = await run_in_threadpool(_store(settings).get_watch, str(tenant_id), watch_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return _watch_out(watch)


@router.patch("/v1/gdrive/watches/{watch_id}", response_model=DriveWatchOut)
async def update_watch(watch_id: str, body: DriveWatchUpdate, tenant_id: TenantId) -> DriveWatchOut:
    settings = get_settings()
    kwargs: dict[str, Any] = {}
    if body.name is not None:
        kwargs["name"] = body.name
    if body.template is not None:
        kwargs["template"] = body.template
    if body.clear_voice:
        kwargs["voice"] = None
    elif body.voice is not None:
        kwargs["voice"] = body.voice
    if body.clips_count is not None:
        kwargs["clips_count"] = body.clips_count
    if body.paused is not None:
        kwargs["paused"] = body.paused
    if not kwargs:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "provide at least one field to update (name, template, voice, clear_voice, clips_count, paused)",
        )
    try:
        watch = await run_in_threadpool(_store(settings).update_watch, str(tenant_id), watch_id, **kwargs)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit("gdrive.watch_updated", watch_id=watch.watch_id, paused=watch.paused)
    return _watch_out(watch)


@router.delete("/v1/gdrive/watches/{watch_id}", response_model=DriveWatchDeleteOut)
async def delete_watch(watch_id: str, tenant_id: TenantId) -> DriveWatchDeleteOut:
    settings = get_settings()
    try:
        await run_in_threadpool(_store(settings).delete_watch, str(tenant_id), watch_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    audit("gdrive.watch_deleted", watch_id=watch_id)
    return DriveWatchDeleteOut(deleted=True, watch_id=watch_id)


@router.post("/v1/gdrive/watches/{watch_id}/sync", response_model=DriveWatchCycleOut)
def sync_watch(
    watch_id: str,
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    body: DriveSyncRunIn | None = None,
) -> DriveWatchCycleOut:
    from video_studio.worker import enqueue

    req_body = body or DriveSyncRunIn()
    if not req_body.rights_attested:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "rights_attested must be true to ingest videos from Google Drive",
        )

    settings = get_settings()
    store = _store(settings)
    drive_client = _drive_client()
    plan_name = _tenant_plan_name(db, tenant_id)
    attested_by = _resolve_attested_by(request, tenant_id, req_body.attested_by)
    lib = ml.TenantMediaLibrary(settings.data_dir, _object_store(settings))

    try:
        watch = store.get_watch(str(tenant_id), watch_id)
        if watch.plan_name != plan_name:
            watch = store.update_watch(str(tenant_id), watch_id, plan_name=plan_name)
        conn_tokens = store._get_connection_with_tokens(str(tenant_id), watch.connection_id)
        if req_body.verify_remote_scopes and not watch.paused:
            drive_client.verify_remote_token_scopes(conn_tokens.access_token)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)

    def _create_job_for_staged_video(job_req: ga.DriveJobCreationRequest) -> str:
        safe_display_name = ingest.clean_filename(job_req.drive_file_name)
        attestation = ml.RightsAttestation(
            rights_attested=True,
            attested_by=attested_by,
            attested_at=datetime.now(UTC),
            license_basis=req_body.license_basis,
            attribution=f"gdrive:{job_req.drive_file_id}",
        )
        media_item = lib.upload(
            tenant_id=tenant_id,
            category="clip",
            filename=safe_display_name,
            data=Path(job_req.staged_path),
            attestation=attestation,
            plan_name=plan_name,
            tags=["gdrive", f"watch:{job_req.watch_id}"],
        )

        upload = Upload(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            filename=safe_display_name,
            content_type=media_item.content_type,
            size_bytes=media_item.size_bytes,
            received_bytes=media_item.size_bytes,
            status=UploadStatus.READY,
            container=media_item.container,
            duration_ms=media_item.duration_ms,
            width=media_item.width,
            height=media_item.height,
            has_audio=bool(media_item.audio_codec),
            sha256=media_item.sha256,
            completed_at=utcnow(),
        )
        dst = ingest.source_path(settings.data_dir, tenant_id, upload.id)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(job_req.staged_path, dst)

        job = Job(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            idempotency_key=f"gdrive:{job_req.watch_id}:{job_req.item_id}"[:128],
            topic=f"Google Drive: {safe_display_name}"[:500],
            template=job_req.template,
            kind="video",
            source_upload_id=upload.id,
            status=JobStatus.QUEUED,
            options={
                "gdrive": {
                    "watch_id": job_req.watch_id,
                    "item_id": job_req.item_id,
                    "drive_file_id": job_req.drive_file_id,
                    "media_id": str(media_item.media_id),
                    "clips_count": job_req.clips_count,
                    "voice": job_req.voice,
                }
            },
        )
        db.add(upload)
        db.flush()
        db.add(job)
        db.commit()
        enqueue(str(job.id))
        return str(job.id)

    try:
        summary = store.run_folder_watch_cycle(
            tenant_id=str(tenant_id),
            watch_id=watch_id,
            client=drive_client,
            job_creator=_create_job_for_staged_video,
        )
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)

    audit(
        "gdrive.watch_synced",
        watch_id=watch_id,
        discovered=summary.discovered_count,
        jobs_created=summary.jobs_created_count,
        duplicates_skipped=summary.duplicates_skipped,
        failed=summary.failed_count,
    )
    return _cycle_out(summary)


@router.get("/v1/gdrive/items", response_model=list[DriveSyncItemOut])
async def list_items(
    tenant_id: TenantId,
    watch_id: Annotated[str | None, Query(max_length=128)] = None,
) -> list[DriveSyncItemOut]:
    settings = get_settings()
    try:
        rows = await run_in_threadpool(_store(settings).list_sync_items, str(tenant_id), watch_id=watch_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return [_item_out(r) for r in rows]


@router.get("/v1/gdrive/items/{item_id}", response_model=DriveSyncItemOut)
async def get_item(item_id: str, tenant_id: TenantId) -> DriveSyncItemOut:
    settings = get_settings()
    try:
        item = await run_in_threadpool(_store(settings).get_sync_item, str(tenant_id), item_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)
    return _item_out(item)


@router.post("/v1/gdrive/items/{item_id}/writeback", response_model=DriveWritebackOut)
def writeback_item(
    item_id: str,
    body: DriveWritebackIn,
    tenant_id: TenantId,
    db: DbSession,
) -> DriveWritebackOut:
    if not body.approved:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "explicit approval (approved=true) is required before writing outputs to Google Drive",
        )

    settings = get_settings()
    store = _store(settings)
    drive_client = _drive_client()

    try:
        item = store.get_sync_item(str(tenant_id), item_id)
        watch = store.get_watch(str(tenant_id), item.watch_id)
        conn_tokens = store._get_connection_with_tokens(str(tenant_id), watch.connection_id)
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)

    if not item.job_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "sync item has no associated job to write back")

    try:
        job_uuid = uuid.UUID(item.job_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "associated job not found") from exc

    job = db.get(Job, job_uuid)
    if job is None or job.tenant_id != tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "associated job not found")
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"associated job status is '{job.status.value}'; only succeeded jobs can be written back to Drive",
        )

    out_dir = storage.job_dir(settings.data_dir, tenant_id, job.id)
    mp4_path = out_dir / "output.mp4"
    if not mp4_path.is_file():
        raise HTTPException(status.HTTP_409_CONFLICT, "rendered output.mp4 is not available for writeback")

    srt_candidate = out_dir / "captions.srt"
    srt_path = srt_candidate if (body.include_captions and srt_candidate.is_file()) else None

    try:
        if body.verify_remote_scopes:
            drive_client.verify_remote_token_scopes(conn_tokens.access_token)
        result = store.write_completed_job_to_drive(
            tenant_id=str(tenant_id),
            item_id=item_id,
            client=drive_client,
            output_mp4_path=mp4_path,
            allowed_output_root=out_dir,
            captions_srt_path=srt_path,
            include_manifest_json=body.include_manifest_json,
        )
    except ga.DriveAutomationError as exc:
        _raise_drive_error(exc)

    audit(
        "gdrive.writeback_completed",
        item_id=result.item_id,
        watch_id=result.watch_id,
        job_id=result.job_id,
        output_drive_file_id=result.output_drive_file_id,
    )
    return _writeback_out(result)
