"""Tenant-scoped credentials for publishing platforms other than YouTube (UPS-683).

A credential is stored sealed with tenant_secrets, keyed by (tenant, platform). Every read filters on the caller's
tenant id, and the tenant id is also the AEAD associated data, so one tenant's credential cannot be used for another.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import publisher
from video_studio.db import PlatformConnection, utcnow
from video_studio.publisher import PublishError
from video_studio.tenant_secrets import SecretError, open_, seal

_LABELS = publisher.PLATFORM_LABELS
_MAX_TOKEN_CHARS = 4096


def _label(platform: str) -> str:
    return _LABELS.get(platform, platform)


def store(db: Session, signing_secret: str, tenant_id: uuid.UUID, platform: str, token: str) -> None:
    """Seal and save the tenant's token for ``platform``, replacing any earlier one."""
    if platform not in publisher.PLATFORMS:
        raise ValueError(f"unsupported platform {platform!r}")
    if not token or len(token) > _MAX_TOKEN_CHARS or not publisher.is_plausible_token(token):
        raise ValueError("the access token is empty, too long, or has spaces or control characters")
    sealed = seal(signing_secret, tenant_id, token)
    row = db.get(PlatformConnection, (tenant_id, platform))
    if row is None:
        db.add(PlatformConnection(tenant_id=tenant_id, platform=platform, token_sealed=sealed))
    else:
        row.token_sealed = sealed
        row.updated_at = utcnow()
    db.flush()


def access_token(db: Session, signing_secret: str, tenant_id: uuid.UUID, platform: str) -> str:
    """The tenant's token for ``platform``. Raises PublishError: kind ``auth`` when there is none or it cannot be read,
    kind ``unsupported_platform`` for a platform with no adapter.
    The message never contains the token."""
    if platform not in publisher.PLATFORMS:
        # The raw name is caller input, so it is not echoed back.
        raise PublishError("unsupported publishing platform", kind="unsupported_platform")
    row = db.execute(
        select(PlatformConnection).where(
            PlatformConnection.tenant_id == tenant_id, PlatformConnection.platform == platform
        )
    ).scalar_one_or_none()
    if row is None:
        raise PublishError(f"this account has not connected {_label(platform)}: connect it in Settings", kind="auth")
    try:
        return open_(signing_secret, tenant_id, row.token_sealed)
    except SecretError:
        raise PublishError(
            f"the stored {_label(platform)} credential cannot be read (was VS_SIGNING_SECRET rotated?): "
            f"connect {_label(platform)} again",
            kind="auth",
        ) from None
