"""REST API for Channel Studio (faceless YouTube channel factory).

Routes (all tenant-authenticated via `TenantId`; cross-tenant lookups return 404):
  POST   /v1/channel-studio/wizard/research-niches
  POST   /v1/channel-studio/wizard/style-frame
  GET    /v1/channel-studio/wizard/style-frames/{frame_id}
  POST   /v1/channel-studio/wizard/voice-samples
  GET    /v1/channel-studio/wizard/voice-samples/{sample_id}
  POST   /v1/channel-studio/channels
  GET    /v1/channel-studio/channels
  GET    /v1/channel-studio/channels/{channel_id}
  PATCH  /v1/channel-studio/channels/{channel_id}
  DELETE /v1/channel-studio/channels/{channel_id}
  GET    /v1/channel-studio/channels/{channel_id}/style-frame
  POST   /v1/channel-studio/channels/{channel_id}/art
  GET    /v1/channel-studio/channels/{channel_id}/art/{kind}
  POST   /v1/channel-studio/channels/{channel_id}/episodes
  POST   /v1/channel-studio/channels/{channel_id}/batches
  GET    /v1/channel-studio/episodes
  GET    /v1/channel-studio/episodes/{episode_id}
  GET    /v1/channel-studio/episodes/{episode_id}/files/{filename}
  POST   /v1/channel-studio/episodes/{episode_id}/approve
  POST   /v1/channel-studio/episodes/{episode_id}/reject
  POST   /v1/channel-studio/episodes/{episode_id}/packaging
  POST   /v1/channel-studio/episodes/{episode_id}/packaging/edit-region
  POST   /v1/channel-studio/thumbnails/legibility
  GET    /v1/channel-studio/batches
  GET    /v1/channel-studio/batches/{batch_id}
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from video_studio import channel_studio as cs
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()


# ---------- Request Schemas ----------


class NicheResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    niches: list[str] = Field(min_length=1, max_length=10)
    use_live_youtube: bool = False


class StyleFrameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    niche: str = Field(min_length=1, max_length=200)
    look_prompt: str = Field(min_length=3, max_length=1000)
    style_id: str | None = Field(default=None, max_length=64)
    palette: list[str] | None = Field(default=None, max_length=8)
    aspect: Literal["vertical", "landscape", "square"] = "vertical"


class VoiceSamplesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    niche: str = Field(min_length=1, max_length=200)
    sample_text: str | None = Field(default=None, max_length=600)
    styles: list[str] = Field(default_factory=lambda: ["calm", "playful"], min_length=2, max_length=2)
    voice_ids: list[str] | None = Field(default=None, min_length=2, max_length=2)


class ChannelStudioCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=200)
    niche: str = Field(min_length=1, max_length=200)
    audience: str = Field(default="", max_length=500)
    tone: str = Field(default="", max_length=200)
    language: str = Field(default="en", max_length=16)
    look_prompt: str = Field(default="", max_length=1000)
    style_frame_id: str | None = Field(default=None, max_length=64)
    style_bible: dict[str, Any] | None = None
    character_id: uuid.UUID | None = None
    narrator_voice: str = Field(default="af_heart", max_length=120)
    narrator_voice_style: str = Field(default="playful", max_length=64)
    narrator_speed: float = Field(default=1.0, ge=0.7, le=1.3)
    script_template: list[dict[str, Any]] | None = None
    episode_length_s: int = Field(default=45, ge=10, le=1800)
    aspect: Literal["vertical", "landscape", "square"] = "vertical"
    cadence: dict[str, Any] | None = None
    packaging_rules: dict[str, Any] | None = None
    drift_threshold: float = Field(default=cs.DEFAULT_DRIFT_THRESHOLD, ge=0.0, le=1.0)
    max_scene_retries: int = Field(default=cs.DEFAULT_MAX_SCENE_RETRIES, ge=0, le=5)
    max_usd_per_episode: float = Field(default=1.50, ge=0.0, le=100.0)


class ChannelStudioPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    niche: str | None = Field(default=None, min_length=1, max_length=200)
    audience: str | None = Field(default=None, max_length=500)
    tone: str | None = Field(default=None, max_length=200)
    language: str | None = Field(default=None, max_length=16)
    look_prompt: str | None = Field(default=None, max_length=1000)
    style_bible: dict[str, Any] | None = None
    character_id: uuid.UUID | None = None
    narrator_voice: str | None = Field(default=None, max_length=120)
    narrator_voice_style: str | None = Field(default=None, max_length=64)
    narrator_speed: float | None = Field(default=None, ge=0.7, le=1.3)
    script_template: list[dict[str, Any]] | None = None
    episode_length_s: int | None = Field(default=None, ge=10, le=1800)
    aspect: Literal["vertical", "landscape", "square"] | None = None
    cadence: dict[str, Any] | None = None
    packaging_rules: dict[str, Any] | None = None
    drift_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    max_scene_retries: int | None = Field(default=None, ge=0, le=5)
    max_usd_per_episode: float | None = Field(default=None, ge=0.0, le=100.0)


class ChannelArtRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cast_labels: list[str] | None = Field(default=None, max_length=8)


class EpisodeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(min_length=2, max_length=500)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    script_override: list[dict[str, Any]] | None = None
    aspect: Literal["vertical", "landscape", "square"] | None = None
    duration_s: int | None = Field(default=None, ge=5, le=1800)
    drift_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    max_scene_retries: int | None = Field(default=None, ge=0, le=5)
    render_mp4: bool = True


class EpisodeBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topics: list[str] = Field(min_length=1, max_length=25)
    name: str | None = Field(default=None, max_length=200)
    aspect: Literal["vertical", "landscape", "square"] | None = None
    duration_s: int | None = Field(default=None, ge=5, le=1800)
    render_mp4: bool = False


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str = Field(default="", max_length=2000)


class PackagingGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    concepts: list[str] | None = Field(default=None, max_length=3)


class RegionEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thumbnail_index: int = Field(default=0, ge=0, le=2)
    instruction: str = Field(min_length=2, max_length=500)
    region: str | dict[str, float] = "subject"
    operation: Literal["brighten", "darken", "saturate", "glow", "inpaint"] = "brighten"
    strength: float = Field(default=1.45, ge=0.2, le=3.0)


class ThumbnailLegibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_b64: str = Field(min_length=8)
    text_overlay: str = Field(default="", max_length=120)
    text_height_ratio: float | None = Field(default=None, gt=0.0, le=1.0)
    min_score: float = Field(default=60.0, ge=0.0, le=100.0)


def _handle_err(exc: Exception) -> None:
    if isinstance(exc, cs.ChannelStudioNotFound):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, cs.ChannelStudioError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    raise exc


# ---------- Wizard Routes ----------


@router.post("/v1/channel-studio/wizard/research-niches")
def wizard_research_niches(body: NicheResearchRequest, tenant_id: TenantId) -> dict[str, Any]:
    _ = tenant_id
    try:
        return cs.research_niches(body.niches, use_live_youtube=body.use_live_youtube, settings=get_settings())
    except Exception as exc:
        _handle_err(exc)
        raise


@router.post("/v1/channel-studio/wizard/style-frame", status_code=status.HTTP_201_CREATED)
def wizard_style_frame(body: StyleFrameRequest, tenant_id: TenantId) -> dict[str, Any]:
    settings = get_settings()
    try:
        return cs.create_wizard_style_frame(
            settings.data_dir,
            tenant_id,
            niche=body.niche,
            look_prompt=body.look_prompt,
            style_id=body.style_id,
            palette=body.palette,
            aspect=body.aspect,
        )
    except Exception as exc:
        _handle_err(exc)
        raise


@router.get("/v1/channel-studio/wizard/style-frames/{frame_id}")
def wizard_get_style_frame(frame_id: uuid.UUID, tenant_id: TenantId) -> FileResponse:
    settings = get_settings()
    try:
        path = cs.load_staging_file(settings.data_dir, tenant_id, f"{frame_id}.png")
    except Exception as exc:
        _handle_err(exc)
        raise
    return FileResponse(path, media_type="image/png", filename=f"style_frame_{frame_id}.png")


@router.post("/v1/channel-studio/wizard/voice-samples", status_code=status.HTTP_201_CREATED)
def wizard_voice_samples(body: VoiceSamplesRequest, tenant_id: TenantId) -> dict[str, Any]:
    settings = get_settings()
    try:
        return cs.create_wizard_voice_samples(
            settings.data_dir,
            tenant_id,
            niche=body.niche,
            sample_text=body.sample_text,
            styles=body.styles,
            voice_ids=body.voice_ids,
            settings=settings,
        )
    except Exception as exc:
        _handle_err(exc)
        raise


@router.get("/v1/channel-studio/wizard/voice-samples/{sample_id}")
def wizard_get_voice_sample(sample_id: uuid.UUID, tenant_id: TenantId) -> FileResponse:
    settings = get_settings()
    try:
        path = cs.load_staging_file(settings.data_dir, tenant_id, f"voice_{sample_id}.wav")
    except Exception as exc:
        _handle_err(exc)
        raise
    return FileResponse(path, media_type="audio/wav", filename=f"voice_sample_{sample_id}.wav")


# ---------- Channel Brain CRUD & Art Routes ----------


@router.post("/v1/channel-studio/channels", status_code=status.HTTP_201_CREATED)
def create_channel_studio(body: ChannelStudioCreate, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    settings = get_settings()
    try:
        row = cs.create_channel(
            db,
            settings.data_dir,
            tenant_id,
            slug=body.slug,
            name=body.name,
            niche=body.niche,
            audience=body.audience,
            tone=body.tone,
            language=body.language,
            look_prompt=body.look_prompt,
            style_frame_id=body.style_frame_id,
            style_bible_override=body.style_bible,
            character_id=body.character_id,
            narrator_voice=body.narrator_voice,
            narrator_voice_style=body.narrator_voice_style,
            narrator_speed=body.narrator_speed,
            script_template=body.script_template,
            episode_length_s=body.episode_length_s,
            aspect=body.aspect,
            cadence=body.cadence,
            packaging_rules=body.packaging_rules,
            drift_threshold=body.drift_threshold,
            max_scene_retries=body.max_scene_retries,
            max_usd_per_episode=body.max_usd_per_episode,
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"channel studio with slug {body.slug!r} already exists") from exc
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.created", channel_id=str(row.id), slug=row.slug)
    return cs.channel_to_dict(row)


@router.get("/v1/channel-studio/channels")
def list_channel_studios(tenant_id: TenantId, db: DbSession) -> list[dict[str, Any]]:
    return [cs.channel_to_dict(r) for r in cs.list_owned_channels(db, tenant_id)]


@router.get("/v1/channel-studio/channels/{channel_id}")
def get_channel_studio(channel_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        row = cs.get_owned_channel(db, tenant_id, channel_id)
    except Exception as exc:
        _handle_err(exc)
        raise
    return cs.channel_to_dict(row)


@router.patch("/v1/channel-studio/channels/{channel_id}")
def patch_channel_studio(
    channel_id: uuid.UUID,
    body: ChannelStudioPatch,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        row = cs.update_channel(db, settings.data_dir, tenant_id, channel_id, body.model_dump(exclude_unset=True))
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.updated", channel_id=str(row.id))
    return cs.channel_to_dict(row)


@router.delete("/v1/channel-studio/channels/{channel_id}")
def delete_channel_studio(channel_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    settings = get_settings()
    try:
        cs.delete_channel(db, settings.data_dir, tenant_id, channel_id)
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.deleted", channel_id=str(channel_id))
    return {"id": str(channel_id), "deleted": True}


@router.get("/v1/channel-studio/channels/{channel_id}/style-frame")
def get_channel_style_frame(channel_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> FileResponse:
    try:
        row = cs.get_owned_channel(db, tenant_id, channel_id)
    except Exception as exc:
        _handle_err(exc)
        raise
    if not row.style_frame_path or not Path(row.style_frame_path).is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "style frame not found")
    return FileResponse(row.style_frame_path, media_type="image/png", filename=f"{row.slug}_style_frame.png")


@router.post("/v1/channel-studio/channels/{channel_id}/art", status_code=status.HTTP_201_CREATED)
def generate_channel_studio_art(
    channel_id: uuid.UUID,
    body: ChannelArtRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        res = cs.generate_channel_art(db, settings.data_dir, tenant_id, channel_id, cast_labels=body.cast_labels)
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.art_generated", channel_id=str(channel_id))
    return res


@router.get("/v1/channel-studio/channels/{channel_id}/art/{kind}")
def download_channel_studio_art(
    channel_id: uuid.UUID,
    kind: Literal["profile", "banner"],
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    try:
        row = cs.get_owned_channel(db, tenant_id, channel_id)
    except Exception as exc:
        _handle_err(exc)
        raise
    target = row.art_profile_path if kind == "profile" else row.art_banner_path
    if not target or not Path(target).is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"channel {kind} art not found")
    return FileResponse(target, media_type="image/png", filename=f"{row.slug}_{kind}.png")


# ---------- Episodes, Batches, Approval Gate & Packaging ----------


@router.post("/v1/channel-studio/channels/{channel_id}/episodes", status_code=status.HTTP_201_CREATED)
def create_channel_episode(
    channel_id: uuid.UUID,
    body: EpisodeCreateRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        ep = cs.produce_episode(
            db,
            settings.data_dir,
            tenant_id,
            channel_id,
            topic=body.topic,
            title=body.title,
            script_override=body.script_override,
            aspect=body.aspect,
            duration_s=body.duration_s,
            drift_threshold=body.drift_threshold,
            max_scene_retries=body.max_scene_retries,
            render_mp4=body.render_mp4,
            settings=settings,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.episode_created", episode_id=str(ep.id), channel_id=str(channel_id))
    return cs.episode_to_dict(ep)


@router.post("/v1/channel-studio/channels/{channel_id}/batches", status_code=status.HTTP_201_CREATED)
def create_channel_batch(
    channel_id: uuid.UUID,
    body: EpisodeBatchRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        batch, episodes = cs.create_batch(
            db,
            settings.data_dir,
            tenant_id,
            channel_id,
            topics=body.topics,
            name=body.name,
            render_mp4=body.render_mp4,
            aspect=body.aspect,
            duration_s=body.duration_s,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.batch_created", batch_id=str(batch.id), channel_id=str(channel_id), count=len(episodes))
    return {
        **cs.batch_to_dict(batch),
        "episodes": [cs.episode_to_dict(e) for e in episodes],
    }


@router.get("/v1/channel-studio/episodes")
def list_channel_episodes(
    tenant_id: TenantId,
    db: DbSession,
    channel_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[dict[str, Any]]:
    return [cs.episode_to_dict(e) for e in cs.list_owned_episodes(db, tenant_id, channel_id=channel_id)]


@router.get("/v1/channel-studio/episodes/{episode_id}")
def get_channel_episode(episode_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        ep = cs.get_owned_episode(db, tenant_id, episode_id)
    except Exception as exc:
        _handle_err(exc)
        raise
    return cs.episode_to_dict(ep)


@router.get("/v1/channel-studio/episodes/{episode_id}/files/{filename}")
def download_channel_episode_file(
    episode_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    settings = get_settings()
    try:
        ep = cs.get_owned_episode(db, tenant_id, episode_id)
        path = cs.resolve_episode_file(settings.data_dir, tenant_id, ep.id, filename)
    except Exception as exc:
        _handle_err(exc)
        raise
    suffix = path.suffix.lower()
    media_type = {
        ".mp4": "video/mp4",
        ".png": "image/png",
        ".wav": "audio/wav",
        ".json": "application/json",
        ".srt": "text/plain; charset=utf-8",
        ".vtt": "text/vtt; charset=utf-8",
    }.get(suffix, "application/octet-stream")
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.post("/v1/channel-studio/episodes/{episode_id}/approve")
def approve_channel_episode(
    episode_id: uuid.UUID,
    body: ApprovalDecisionRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        ep = cs.decide_episode_approval(db, tenant_id, episode_id, decision="approve", notes=body.notes)
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.episode_approved", episode_id=str(ep.id))
    return cs.episode_to_dict(ep)


@router.post("/v1/channel-studio/episodes/{episode_id}/reject")
def reject_channel_episode(
    episode_id: uuid.UUID,
    body: ApprovalDecisionRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        ep = cs.decide_episode_approval(db, tenant_id, episode_id, decision="reject", notes=body.notes)
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.episode_rejected", episode_id=str(ep.id))
    return cs.episode_to_dict(ep)


@router.post("/v1/channel-studio/episodes/{episode_id}/packaging", status_code=status.HTTP_201_CREATED)
def create_episode_packaging(
    episode_id: uuid.UUID,
    body: PackagingGenerateRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        pkg = cs.generate_episode_packaging(db, settings.data_dir, tenant_id, episode_id, custom_concepts=body.concepts)
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.packaging_generated", episode_id=str(episode_id))
    return pkg


@router.post("/v1/channel-studio/episodes/{episode_id}/packaging/edit-region")
def edit_episode_packaging_region(
    episode_id: uuid.UUID,
    body: RegionEditRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    settings = get_settings()
    try:
        res = cs.edit_episode_thumbnail_region(
            db,
            settings.data_dir,
            tenant_id,
            episode_id,
            thumbnail_index=body.thumbnail_index,
            instruction=body.instruction,
            region=body.region,
            operation=body.operation,
            strength=body.strength,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _handle_err(exc)
        raise
    audit("channel_studio.thumbnail_region_edited", episode_id=str(episode_id), thumbnail_index=body.thumbnail_index)
    return res


@router.post("/v1/channel-studio/thumbnails/legibility")
def check_thumbnail_legibility(body: ThumbnailLegibilityRequest, tenant_id: TenantId) -> dict[str, Any]:
    _ = tenant_id
    try:
        img_bytes = cs.decode_base64_image(body.image_b64)
        return cs.score_thumbnail_legibility(
            img_bytes,
            text_overlay=body.text_overlay,
            text_height_ratio=body.text_height_ratio,
            min_score=body.min_score,
        )
    except Exception as exc:
        _handle_err(exc)
        raise


@router.get("/v1/channel-studio/batches")
def list_channel_batches(
    tenant_id: TenantId,
    db: DbSession,
    channel_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[dict[str, Any]]:
    return [cs.batch_to_dict(b) for b in cs.list_owned_batches(db, tenant_id, channel_id=channel_id)]


@router.get("/v1/channel-studio/batches/{batch_id}")
def get_channel_batch(batch_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        b = cs.get_owned_batch(db, tenant_id, batch_id)
    except Exception as exc:
        _handle_err(exc)
        raise
    return cs.batch_to_dict(b)
