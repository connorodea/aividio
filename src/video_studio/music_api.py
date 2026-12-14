"""Commercial-licensed AI music generation HTTP API (`/v1/music/*`, VS-10-007).

Routes (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  GET    /v1/music/models                      List verified commercial-use AI music models, licenses, and tenant quotas
  POST   /v1/music/estimate                    Validate prompt/model/license and estimate cost + quota usage
  POST   /v1/music/tracks                      Generate a commercial-licensed AI music track (supports Idempotency-Key)
  GET    /v1/music/tracks                      List generated AI music tracks owned by the authenticated tenant
  GET    /v1/music/tracks/{track_id}           Inspect one owned AI music track (metadata, license, provenance)
  GET    /v1/music/tracks/{track_id}/audio     Download verified WAV audio bytes for an owned track
  POST   /v1/music/tracks/{track_id}/save-to-library  Save an owned AI music track into the Tenant Media Library
  POST   /v1/music/tracks/{track_id}/render    Queue a 9:16 video render job using this AI music track as music bed
  DELETE /v1/music/tracks/{track_id}           Delete an owned AI music track and its stored bytes
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from video_studio import music_gen as mg
from video_studio.api import DbSession, JobCreate, JobOut, TenantId, create_job
from video_studio.config import get_settings
from video_studio.db import Tenant, utcnow
from video_studio.usage import plan_for

router = APIRouter()


class MusicModelOut(BaseModel):
    id: str
    name: str
    provider: str
    upstream_model: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    license_doc: str
    paid: bool
    unit: str
    unit_price_usd: float | None
    price_env_var: str | None
    price_reason: str | None
    configured: bool
    config_reason: str | None
    min_duration_s: int
    max_duration_s: int
    instrumental_only: bool
    supports_seed: bool
    supports_bpm: bool
    description: str


class MusicModelsResponseOut(BaseModel):
    models: list[MusicModelOut]
    blocked_non_commercial_models: list[str]
    license_doc: str
    copyright_policy: str
    plan: str
    max_duration_s: int
    monthly_tracks_used: int
    monthly_tracks_limit: int
    remaining_tracks: int


class MusicEstimateIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=600)
    model_id: str = Field(default=mg.DEFAULT_MODEL_ID, max_length=120)
    duration_s: int = Field(default=15, ge=1, le=600)
    mood: str = Field(default="upbeat", max_length=32)
    genre: str = Field(default="electronic", max_length=32)
    bpm: int | None = Field(default=None, ge=40, le=240)
    instrumental: bool = True


class MusicEstimateOut(BaseModel):
    model_id: str
    provider: str
    upstream_model: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    license_doc: str
    prompt: str
    mood: str
    genre: str
    bpm: int
    duration_s: int
    instrumental: bool
    paid: bool
    requires_approval: bool
    configured: bool
    config_reason: str | None
    unit_price_usd: float | None
    estimated_usd: float | None
    price_reason: str | None
    max_usd_per_track: float
    plan: str
    monthly_tracks_used: int
    monthly_tracks_limit: int
    remaining_tracks: int


class MusicTrackCreateIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=600)
    title: str | None = Field(default=None, max_length=200)
    model_id: str = Field(default=mg.DEFAULT_MODEL_ID, max_length=120)
    duration_s: int = Field(default=15, ge=1, le=600)
    mood: str = Field(default="upbeat", max_length=32)
    genre: str = Field(default="electronic", max_length=32)
    bpm: int | None = Field(default=None, ge=40, le=240)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    instrumental: bool = True
    approve_paid: bool = False
    save_to_library: bool = True


class MusicTrackOut(BaseModel):
    id: str
    tenant_id: str
    title: str
    prompt: str
    model_id: str
    provider: str
    upstream_model: str
    mood: str
    genre: str
    bpm: int
    seed: int
    instrumental: bool
    duration_ms: int
    sample_rate: int
    channels: int
    audio_codec: str
    content_type: str
    size_bytes: int
    sha256: str
    object_key: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    provenance: dict[str, Any]
    cost_usd: float
    reservation_id: str | None
    media_id: str | None
    created_at: str


class MusicLibraryLinkOut(BaseModel):
    track: MusicTrackOut
    media_item: dict[str, Any]


class MusicTrackRenderIn(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    template: str | None = Field(default=None, max_length=64)
    script: str | None = Field(default=None, max_length=12000)
    voice: str | None = Field(default=None, max_length=120)
    visuals: str | None = Field(default=None, max_length=32)
    music_gain_db: float | None = Field(default=-18.0, ge=-48.0, le=0.0)
    music_duck: bool = True


class MusicDeleteOut(BaseModel):
    deleted: bool
    track_id: str


def _raise_for_music_error(exc: mg.MusicGenError) -> NoReturn:
    headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s is not None else None
    raise HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers) from exc


def _track_out(row: Any) -> MusicTrackOut:
    return MusicTrackOut.model_validate(mg.serialize_track(row))


@router.get("/v1/music/models", response_model=MusicModelsResponseOut)
def get_music_models(tenant_id: TenantId, db: DbSession) -> MusicModelsResponseOut:
    """List verified commercial-use AI music models, license terms, pricing config, and tenant quota status."""
    settings = get_settings()
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
    plan_name = plan_for(tenant).name
    limits = mg.plan_limit_for(plan_name)
    used, monthly_limit, _ = mg.tenant_monthly_tracks_used(db, tenant, utcnow())
    models = [MusicModelOut.model_validate(m) for m in mg.list_commercial_models(settings)]
    return MusicModelsResponseOut(
        models=models,
        blocked_non_commercial_models=sorted(mg.BLOCKED_NON_COMMERCIAL_MODELS),
        license_doc=mg.LICENSE_DOC_PATH,
        copyright_policy=mg.COPYRIGHT_POLICY,
        plan=plan_name,
        max_duration_s=limits.max_duration_s,
        monthly_tracks_used=used,
        monthly_tracks_limit=monthly_limit,
        remaining_tracks=max(0, monthly_limit - used),
    )


@router.post("/v1/music/estimate", response_model=MusicEstimateOut)
def post_music_estimate(
    body: MusicEstimateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicEstimateOut:
    """Dry-run validation and cost/quota estimate for an AI music generation request."""
    settings = get_settings()
    try:
        est = mg.compute_estimate(
            db,
            settings,
            tenant_id,
            prompt=body.prompt,
            model_id=body.model_id,
            duration_s=body.duration_s,
            mood=body.mood,
            genre=body.genre,
            bpm=body.bpm,
            instrumental=body.instrumental,
        )
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return MusicEstimateOut.model_validate(est)


@router.post("/v1/music/tracks", status_code=status.HTTP_201_CREATED, response_model=MusicTrackOut)
def post_music_track(
    body: MusicTrackCreateIn,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MusicTrackOut:
    """Generate a commercial-licensed original instrumental AI music track."""
    settings = get_settings()
    try:
        row = mg.generate_music_track(
            db,
            settings,
            tenant_id,
            prompt=body.prompt,
            title=body.title,
            model_id=body.model_id,
            duration_s=body.duration_s,
            mood=body.mood,
            genre=body.genre,
            bpm=body.bpm,
            seed=body.seed,
            instrumental=body.instrumental,
            approve_paid=body.approve_paid,
            save_to_library=body.save_to_library,
            idempotency_key=idempotency_key,
        )
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return _track_out(row)


@router.get("/v1/music/tracks", response_model=list[MusicTrackOut])
def list_tracks(
    tenant_id: TenantId,
    db: DbSession,
    model_id: Annotated[str | None, Query(description="Filter by commercial model ID")] = None,
    mood: Annotated[str | None, Query(description="Filter by mood")] = None,
    genre: Annotated[str | None, Query(description="Filter by genre")] = None,
    q: Annotated[str | None, Query(description="Case-insensitive title or prompt substring")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[MusicTrackOut]:
    """List generated AI music tracks belonging to the authenticated tenant."""
    rows = mg.list_music_tracks(
        db,
        tenant_id,
        model_id=model_id,
        mood=mood,
        genre=genre,
        q=q,
        limit=limit,
        offset=offset,
    )
    return [_track_out(row) for row in rows]


@router.get("/v1/music/tracks/{track_id}", response_model=MusicTrackOut)
def get_track(
    track_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicTrackOut:
    """Inspect metadata, commercial license, and provenance for one owned AI music track."""
    try:
        row = mg.get_music_track(db, tenant_id, track_id)
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return _track_out(row)


@router.get("/v1/music/tracks/{track_id}/audio")
def download_track_audio(
    track_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download the SHA-256 verified WAV audio bytes of an owned AI music track."""
    settings = get_settings()
    try:
        row = mg.get_music_track(db, tenant_id, track_id)
        path = mg.resolve_verified_track_file(settings, row)
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return FileResponse(
        path=path,
        media_type=row.content_type or "audio/wav",
        filename=f"music-{row.id}.wav",
        headers={"X-Music-SHA256": row.sha256, "X-Music-License": row.license_id},
    )


@router.post("/v1/music/tracks/{track_id}/save-to-library", response_model=MusicLibraryLinkOut)
def save_track_to_library_route(
    track_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicLibraryLinkOut:
    """Register an owned AI music track in the Tenant Media Library (`category=music`) for video job reuse."""
    settings = get_settings()
    try:
        row = mg.get_music_track(db, tenant_id, track_id)
        updated, media_item = mg.save_track_to_media_library(db, settings, tenant_id, row)
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return MusicLibraryLinkOut(track=_track_out(updated), media_item=media_item)


@router.post("/v1/music/tracks/{track_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render_with_music_track(
    track_id: uuid.UUID,
    body: MusicTrackRenderIn,
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JobOut:
    """Queue a 9:16 video render job with this commercial-licensed AI music track as its ducked background bed."""
    settings = get_settings()
    try:
        row = mg.get_music_track(db, tenant_id, track_id)
        updated, _ = mg.save_track_to_media_library(db, settings, tenant_id, row)
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    assert updated.media_id is not None
    job_kwargs: dict[str, Any] = {
        "topic": body.topic,
        "music_media_id": updated.media_id,
        "music_duck": body.music_duck,
    }
    if body.template is not None:
        job_kwargs["template"] = body.template
    if body.script is not None:
        job_kwargs["script"] = body.script
    if body.voice is not None:
        job_kwargs["voice"] = body.voice
    if body.visuals is not None:
        job_kwargs["visuals"] = body.visuals
    if body.music_gain_db is not None:
        job_kwargs["music_gain_db"] = body.music_gain_db
    job_in = JobCreate(**job_kwargs)
    return create_job(
        body=job_in,
        request=request,
        tenant_id=tenant_id,
        db=db,
        idempotency_key=idempotency_key,
    )


@router.delete("/v1/music/tracks/{track_id}", response_model=MusicDeleteOut)
def delete_track(
    track_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> MusicDeleteOut:
    """Delete an owned AI music track from the database and tenant storage."""
    settings = get_settings()
    try:
        result = mg.delete_music_track(db, settings, tenant_id, track_id)
    except mg.MusicGenError as exc:
        _raise_for_music_error(exc)
    return MusicDeleteOut.model_validate(result)
