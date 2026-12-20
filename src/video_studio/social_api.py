"""Social platform accounts per channel (VS-07-010, VS-09-001, docs/PUBLICATIONS.md "Social platforms").

GET    /v1/channels/{id}/platforms                 the channel's connected social accounts (no tokens)
GET    /v1/channels/{id}/platforms/{platform}
PUT    /v1/channels/{id}/platforms/{platform}      connect or replace: account_name, account_id, access_token
DELETE /v1/channels/{id}/platforms/{platform}      disconnect; approved records fail at upload until reconnected

platform is tiktok, instagram, x or linkedin. Posts are created through /v1/publications with a "platform" field.
Another tenant's channel is 404 on every route here.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import channels, social
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import ChannelPlatformAccount
from video_studio.observability import audit

router = APIRouter()

PlatformName = Literal["tiktok", "instagram", "x", "linkedin"]


class AccountIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Public handle: TikTok @name, Instagram username, X @handle, or LinkedIn vanity slug.
    account_name: str = Field(min_length=1, max_length=64)
    # Instagram: numeric business account id; LinkedIn: author URN (urn:li:person:... or urn:li:organization:...).
    # Leave unset for TikTok and X.
    account_id: str | None = Field(default=None, max_length=64)
    # Not length-limited here on purpose: a validation error would echo it back. social.validate_token checks it.
    access_token: str = Field(default="", repr=False)


class AccountOut(BaseModel):
    channel_id: uuid.UUID
    platform: str
    account_name: str
    account_id: str | None
    connected: bool
    created_at: datetime
    updated_at: datetime


def _out(row: ChannelPlatformAccount) -> AccountOut:
    return AccountOut(
        channel_id=row.channel_profile_id,
        platform=row.platform,
        account_name=row.account_name,
        account_id=row.account_id,
        connected=bool(row.token_sealed),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _channel(db, tenant_id: uuid.UUID, profile_id: uuid.UUID):
    profile = channels.owned(db, tenant_id, profile_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
    return profile


def _account(db, tenant_id: uuid.UUID, profile_id: uuid.UUID, platform: str) -> ChannelPlatformAccount:
    row = social.account(db, tenant_id, profile_id, platform)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "platform account not found")
    return row


@router.get("/v1/channels/{profile_id}/platforms", response_model=list[AccountOut])
def list_accounts(profile_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> list[AccountOut]:
    _channel(db, tenant_id, profile_id)
    return [_out(r) for r in social.accounts(db, tenant_id, profile_id)]


@router.get("/v1/channels/{profile_id}/platforms/{platform}", response_model=AccountOut)
def get_account(profile_id: uuid.UUID, platform: PlatformName, tenant_id: TenantId, db: DbSession) -> AccountOut:
    _channel(db, tenant_id, profile_id)
    return _out(_account(db, tenant_id, profile_id, platform))


@router.put("/v1/channels/{profile_id}/platforms/{platform}", response_model=AccountOut)
def put_account(
    profile_id: uuid.UUID, platform: PlatformName, body: AccountIn, tenant_id: TenantId, db: DbSession
) -> AccountOut:
    profile = _channel(db, tenant_id, profile_id)
    try:
        row = social.connect(
            db,
            get_settings().signing_secret,
            profile,
            platform,
            account_name=body.account_name,
            account_id=body.account_id,
            token=body.access_token,
        )
    except social.SocialError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    db.commit()
    audit("social.account_connected", channel_id=str(profile.id), platform=platform)
    return _out(row)


@router.delete("/v1/channels/{profile_id}/platforms/{platform}")
def delete_account(profile_id: uuid.UUID, platform: PlatformName, tenant_id: TenantId, db: DbSession) -> dict:
    _channel(db, tenant_id, profile_id)
    row = _account(db, tenant_id, profile_id, platform)
    db.delete(row)
    db.commit()
    audit("social.account_disconnected", channel_id=str(profile_id), platform=platform)
    return {"channel_id": str(profile_id), "platform": platform, "disconnected": True}
