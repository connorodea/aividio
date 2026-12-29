"""Channel profiles (docs/CHANNELS.md).

  POST   /v1/channels                        create a profile (version 1)
  GET    /v1/channels                        this tenant's profiles
  GET    /v1/channels/{id}                   the profile and its current config
  GET    /v1/channels/{id}/versions/{n}      an older config, as a job made from it saw it
  PATCH  /v1/channels/{id}                   edit; a config change writes a new version
  PUT    /v1/channels/{id}/credential        connect a YouTube credential (checked against youtube_channel_id)
  DELETE /v1/channels/{id}/credential
Pass a profile id as `channel_id` in POST /v1/jobs.
"""

import logging
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from video_studio import channel_presets, channels
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import ChannelProfile, ChannelProfileVersion, utcnow
from video_studio.observability import audit

log = logging.getLogger(__name__)

router = APIRouter()

# A fixed text: the lookup error stays in the server log, so nothing from the credential or Google reaches a client.
YOUTUBE_CHECK_FAILED = (
    "could not check the credential with YouTube; make a new one with `video-studio youtube login` (it needs the "
    "youtube.readonly scope) and try again"
)


class ChannelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(pattern=channels.SLUG)
    name: str = Field(min_length=1, max_length=200)
    youtube_channel_id: str | None = Field(default=None, pattern=channels.YOUTUBE_CHANNEL_ID.pattern)
    config: channels.ChannelConfig = Field(default_factory=channels.ChannelConfig)


class ChannelPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    # Changing it disconnects the credential (it belonged to the old channel). null clears it.
    youtube_channel_id: str | None = Field(default=None, pattern=channels.YOUTUBE_CHANNEL_ID.pattern)
    # The whole config; it replaces the current one as a new version.
    config: channels.ChannelConfig | None = None


class CredentialIn(BaseModel):
    """An OAuth "authorized user" credential, as written by `video-studio youtube login` (token file)."""

    model_config = ConfigDict(extra="ignore")
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str = Field(min_length=1, max_length=512, repr=False)
    refresh_token: str = Field(min_length=1, max_length=2048, repr=False)
    # Fixed: the server refreshes the token at this address, so a caller must not choose it (SSRF).
    token_uri: Literal["https://oauth2.googleapis.com/token"] = "https://oauth2.googleapis.com/token"  # noqa: S105


class ChannelOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    version: int
    youtube_channel_id: str | None
    credential: dict
    config: dict
    created_at: datetime
    updated_at: datetime


def _out(db, profile: ChannelProfile) -> ChannelOut:
    return ChannelOut(
        id=profile.id,
        slug=profile.slug,
        name=profile.name,
        version=profile.version,
        youtube_channel_id=profile.youtube_channel_id,
        credential=channels.describe_binding(profile),
        config=channels.current_version(db, profile).config,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


def _owned(db, tenant_id: uuid.UUID, profile_id: uuid.UUID, *, lock: bool = False) -> ChannelProfile:
    profile = channels.owned(db, tenant_id, profile_id, lock=lock)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
    return profile


def _lookup(authorized_user: dict) -> str:
    """Which channel the credential acts for. A module attribute so tests can replace the network call."""
    from video_studio.youtube import channel_id_for

    return channel_id_for(authorized_user)


def _validate_channel_voice(db, tenant_id: uuid.UUID, config: channels.ChannelConfig | None) -> None:
    if config is None or config.voice is None:
        return
    from video_studio import voice_cloning

    voice = config.voice
    if voice.startswith(voice_cloning.CUSTOM_PREFIX):
        uid = voice_cloning.custom_voice_uuid(voice)
        if uid is None or voice_cloning.get_owned_voice(db, tenant_id, uid) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "custom voice not found")


@router.post("/v1/channels", status_code=status.HTTP_201_CREATED, response_model=ChannelOut)
def create_channel(body: ChannelCreate, tenant_id: TenantId, db: DbSession) -> ChannelOut:
    _validate_channel_voice(db, tenant_id, body.config)
    try:
        profile = channels.create(db, tenant_id, body.slug, body.name, body.config, body.youtube_channel_id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a channel with slug {body.slug!r} already exists") from exc
    audit("channel.created", channel_id=str(profile.id))
    return _out(db, profile)


@router.get("/v1/channels", response_model=list[ChannelOut])
def list_channels(tenant_id: TenantId, db: DbSession) -> list[ChannelOut]:
    rows = db.execute(
        select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id).order_by(ChannelProfile.slug)
    ).scalars()
    return [_out(db, p) for p in rows]


class ChannelPresetImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str | None = Field(default=None, pattern=channels.SLUG)
    name: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class ChannelPresetOut(BaseModel):
    key: str
    slug: str
    name: str
    description: str
    paused: Literal[True] = True
    config: dict
    production_defaults: dict


@router.get("/v1/channels/presets", response_model=list[ChannelPresetOut])
def list_channel_presets_endpoint(tenant_id: TenantId) -> list[ChannelPresetOut]:
    _ = tenant_id
    return [
        ChannelPresetOut(
            key=p.key,
            slug=p.slug,
            name=p.name,
            description=p.description,
            paused=p.paused,
            config=p.config.model_dump(mode="json"),
            production_defaults=p.production_defaults,
        )
        for p in channel_presets.list_channel_presets()
    ]


@router.post("/v1/channels/presets/{preset_key}/import", status_code=status.HTTP_201_CREATED, response_model=ChannelOut)
def import_channel_preset_endpoint(
    preset_key: str,
    tenant_id: TenantId,
    db: DbSession,
    body: ChannelPresetImportIn | None = None,
) -> ChannelOut:
    try:
        profile = channel_presets.import_channel_preset(
            db,
            tenant_id,
            preset_key,
            slug=body.slug if body is not None else None,
            name=body.name if body is not None else None,
        )
        db.commit()
    except channel_presets.ChannelPresetConflictError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except channel_presets.ChannelPresetError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "a channel with that slug already exists") from exc
    except Exception:
        db.rollback()
        raise
    audit("channel.preset_imported", channel_id=str(profile.id), preset=preset_key)
    return _out(db, profile)


@router.get("/v1/channels/{profile_id}", response_model=ChannelOut)
def get_channel(profile_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ChannelOut:
    return _out(db, _owned(db, tenant_id, profile_id))


@router.get("/v1/channels/{profile_id}/versions/{version}")
def get_channel_version(profile_id: uuid.UUID, version: int, tenant_id: TenantId, db: DbSession) -> dict:
    profile = _owned(db, tenant_id, profile_id)
    row = db.get(ChannelProfileVersion, (profile.id, version))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    return {"version": row.version, "config": row.config, "created_at": row.created_at}


@router.patch("/v1/channels/{profile_id}", response_model=ChannelOut)
def patch_channel(profile_id: uuid.UUID, body: ChannelPatch, tenant_id: TenantId, db: DbSession) -> ChannelOut:
    # Locked so two concurrent edits cannot both write version N+1.
    _validate_channel_voice(db, tenant_id, body.config)
    profile = _owned(db, tenant_id, profile_id, lock=True)
    before = (profile.version, profile.youtube_channel_id)
    channels.update(
        db,
        profile,
        name=body.name,
        config=body.config,
        youtube_channel_id=body.youtube_channel_id,
        set_channel_id="youtube_channel_id" in body.model_fields_set,
    )
    db.commit()
    audit(
        "channel.updated",
        channel_id=str(profile.id),
        version=profile.version,
        new_version=profile.version != before[0],
        destination_changed=profile.youtube_channel_id != before[1],
    )
    return _out(db, profile)


@router.put("/v1/channels/{profile_id}/credential", response_model=ChannelOut)
def put_credential(profile_id: uuid.UUID, body: CredentialIn, tenant_id: TenantId, db: DbSession) -> ChannelOut:
    from video_studio.tenant_secrets import SecretError
    from video_studio.youtube import PublishError

    profile = _owned(db, tenant_id, profile_id, lock=True)
    try:
        channels.bind_credential(db, get_settings().signing_secret, profile, body.model_dump(), _lookup)
    except channels.ChannelError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except PublishError as exc:
        db.rollback()
        log.warning("channel %s: YouTube credential check failed: %s", profile.id, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, YOUTUBE_CHECK_FAILED) from exc
    except SecretError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    db.commit()
    audit("channel.credential_connected", channel_id=str(profile.id))
    return _out(db, profile)


@router.delete("/v1/channels/{profile_id}/credential", status_code=status.HTTP_204_NO_CONTENT)
def delete_credential(profile_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    profile = _owned(db, tenant_id, profile_id, lock=True)
    profile.credential_sealed = profile.credential_channel_id = profile.credential_bound_at = None
    profile.updated_at = utcnow()
    db.commit()
    audit("channel.credential_disconnected", channel_id=str(profile.id))
