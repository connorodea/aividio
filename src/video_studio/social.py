"""Social publishing (VS-07-010, VS-09-001): TikTok, Instagram Reels, X and LinkedIn through their official APIs, on the
same publication records, approval, deduplication and scheduling queue as YouTube (docs/PUBLICATIONS.md, "Social
platforms").

* Credentials: one ``ChannelPlatformAccount`` per (channel profile, platform), its access token sealed with
  tenant_secrets. Every read filters on the tenant, so another tenant's key finds nothing (404 at the API).
* Scheduling: a social record with ``publish_at`` waits in the queue (``publications._due``) until that time, then the
  worker's publish task claims it once. A worker restart changes nothing: the row is in the database.
* Outcomes: the platform adapters (``tiktok.py``, ``instagram.py``, ``x_publisher.py``, ``linkedin.py``) classify
  failures the same way the YouTube uploader does, so retry, reconciliation and failure follow
  ``publications.run_upload``'s rules.
* No browser automation: the only network calls are each platform's documented official HTTP API.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import publisher, scorecard
from video_studio.config import get_settings
from video_studio.db import ChannelPlatformAccount, ChannelProfile, Publication, utcnow
from video_studio.db import PublicationState as S
from video_studio.publications import PublicationError, metadata_of, sha256_file
from video_studio.publisher import PublishError, PublishStatus
from video_studio.tenant_secrets import SecretError, open_, seal

YOUTUBE = "youtube"
SOCIAL_PLATFORMS = frozenset({"tiktok", "instagram", "x", "linkedin"})
ALL_PLATFORMS = frozenset({YOUTUBE}) | SOCIAL_PLATFORMS
MAX_ATTEMPTS = 5
MAX_TOKEN_CHARS = 4096
# Privacy values a social record may carry, mapped to what the platform accepts. Other values are refused at create.
PRIVACY = {
    "tiktok": {"private": "SELF_ONLY", "public": "PUBLIC_TO_EVERYONE"},
    "instagram": {"public": "public"},
    "x": {"public": "public"},
    "linkedin": {"public": "PUBLIC"},
}
CAPTION_LIMIT = {"tiktok": 2200, "instagram": 2200, "x": 280, "linkedin": 3000}
_ACCOUNT_NAME = {
    "tiktok": re.compile(r"^[A-Za-z0-9._]{2,24}$"),
    "instagram": re.compile(r"^[A-Za-z0-9._]{1,30}$"),
    "x": re.compile(r"^[A-Za-z0-9_]{1,15}$"),
    "linkedin": re.compile(r"^[A-Za-z0-9._-]{1,64}$"),
}
_ACCOUNT_ID = re.compile(r"^[0-9]{1,32}$")
_LINKEDIN_AUTHOR_URN = re.compile(r"^urn:li:(person|organization):[A-Za-z0-9_-]{1,40}$")
_LINKEDIN_POST_URN = re.compile(r"^urn:li:(share|ugcPost):[A-Za-z0-9_-]{1,64}$")
_TIKTOK_URL = "https://www.tiktok.com/@{handle}/video/{post_id}"
_X_URL = "https://x.com/{handle}/status/{post_id}"
_LINKEDIN_URL = "https://www.linkedin.com/feed/update/{post_id}/"
_POLL_BATCH = 50


class SocialError(PublicationError):
    """A request for a social account or post that cannot be done as asked. The message is safe to show."""


def label(platform: str) -> str:
    return publisher.PLATFORM_LABELS.get(platform, platform)


def validate_account(platform: str, account_name: str, account_id: str | None) -> str | None:
    """The account id to store (None for TikTok and X). Raises SocialError for a platform or handle that cannot work."""
    if platform not in SOCIAL_PLATFORMS:
        raise SocialError(f"unsupported platform: choose one of {', '.join(sorted(SOCIAL_PLATFORMS))}")
    if not isinstance(account_name, str) or not _ACCOUNT_NAME[platform].fullmatch(account_name):
        raise SocialError(
            f"the {label(platform)} account name has characters or a length {label(platform)} does not allow"
        )
    if platform == "instagram":
        if not account_id or not _ACCOUNT_ID.fullmatch(account_id):
            raise SocialError("Instagram needs the numeric business account id (--account-id)")
        return account_id
    if platform == "linkedin":
        if not account_id or not _LINKEDIN_AUTHOR_URN.fullmatch(account_id):
            raise SocialError(
                "LinkedIn needs the author URN (--account-id, e.g. urn:li:person:... or urn:li:organization:...)"
            )
        return account_id
    if account_id:
        raise SocialError(f"{label(platform)} does not take an account id; give only the account name")
    return None


def validate_token(token: str) -> None:
    if not token or len(token) > MAX_TOKEN_CHARS or not publisher.is_plausible_token(token):
        raise SocialError("the access token is empty, too long, or has spaces or control characters")


def connect(
    db: Session,
    signing_secret: str,
    profile: ChannelProfile,
    platform: str,
    *,
    account_name: str,
    account_id: str | None,
    token: str,
) -> ChannelPlatformAccount:
    """Store (or replace) the channel's account for ``platform``. The token is sealed; it is never returned."""
    account_id = validate_account(platform, account_name, account_id)
    validate_token(token)
    sealed = seal(signing_secret, profile.tenant_id, token)
    row = db.get(ChannelPlatformAccount, (profile.id, platform))
    if row is None:
        row = ChannelPlatformAccount(
            channel_profile_id=profile.id,
            platform=platform,
            tenant_id=profile.tenant_id,
            account_name=account_name,
            account_id=account_id,
            token_sealed=sealed,
        )
        db.add(row)
    else:
        row.account_name, row.account_id, row.token_sealed = account_name, account_id, sealed
        row.updated_at = utcnow()
    db.flush()
    return row


def account(db: Session, tenant_id: uuid.UUID, profile_id: uuid.UUID, platform: str) -> ChannelPlatformAccount | None:
    return db.execute(
        select(ChannelPlatformAccount).where(
            ChannelPlatformAccount.tenant_id == tenant_id,
            ChannelPlatformAccount.channel_profile_id == profile_id,
            ChannelPlatformAccount.platform == platform,
        )
    ).scalar_one_or_none()


def accounts(db: Session, tenant_id: uuid.UUID, profile_id: uuid.UUID) -> list[ChannelPlatformAccount]:
    return list(
        db.execute(
            select(ChannelPlatformAccount)
            .where(
                ChannelPlatformAccount.tenant_id == tenant_id,
                ChannelPlatformAccount.channel_profile_id == profile_id,
            )
            .order_by(ChannelPlatformAccount.platform)
        ).scalars()
    )


def open_token(signing_secret: str, row: ChannelPlatformAccount) -> str:
    """The account's token. Raises PublishError kind ``auth`` when it cannot be read; the message omits the token."""
    try:
        return open_(signing_secret, row.tenant_id, row.token_sealed)
    except SecretError:
        raise PublishError(
            f"the stored {label(row.platform)} credential cannot be read (was VS_SIGNING_SECRET rotated?): "
            f"connect {label(row.platform)} again",
            kind="auth",
        ) from None


def privacy_for(platform: str, privacy: str) -> str:
    """The platform's value for a record's privacy. Raises SocialError when the platform has no such mode."""
    mapped = PRIVACY.get(platform, {}).get(privacy)
    if mapped is None:
        allowed = " or ".join(sorted(PRIVACY.get(platform, {})))
        raise SocialError(
            f"{label(platform)} posts can be {allowed} through the API; {privacy!r} is not available for this platform"
        )
    return mapped


def caption_for(title: str, description: str, platform: str) -> str:
    """The text sent as the post caption: title, then description, cut to the platform's limit in its own units."""
    text = f"{title}\n\n{description}".strip() if description else title
    return _clip(text, CAPTION_LIMIT.get(platform, 2200))


def _clip(text: str, limit: int) -> str:
    """Shortest prefix of ``text`` within ``limit`` UTF-16 code units (TikTok counts them that way)."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return text[:i]
    return text


def check_create(
    db: Session,
    profile: ChannelProfile,
    platform: str,
    privacy: str,
) -> ChannelPlatformAccount:
    """Refuse a social record the platform cannot take: no account connected, or a privacy it has no mode for."""
    privacy_for(platform, privacy)
    row = account(db, profile.tenant_id, profile.id, platform)
    if row is None:
        raise SocialError(f"connect {label(platform)} to this channel first")
    return row


def destination_meta(row: ChannelPlatformAccount) -> dict:
    """What a social record stores about its destination, so a later change of account is caught before upload."""
    meta = {"destination_account": row.account_name, "destination_platform": row.platform}
    if row.account_id is not None:
        meta["destination_account_id"] = row.account_id
    return meta


def post_url(platform: str, handle: str, status: PublishStatus) -> str | None:
    if status.post_url:
        return status.post_url
    if platform == "tiktok" and status.post_id and _ACCOUNT_NAME["tiktok"].fullmatch(handle):
        return _TIKTOK_URL.format(handle=handle, post_id=status.post_id)
    if (
        platform == "x"
        and status.post_id
        and _ACCOUNT_ID.fullmatch(status.post_id)
        and _ACCOUNT_NAME["x"].fullmatch(handle)
    ):
        return _X_URL.format(handle=handle, post_id=status.post_id)
    if platform == "linkedin" and status.post_id and _LINKEDIN_POST_URN.fullmatch(status.post_id):
        return _LINKEDIN_URL.format(post_id=status.post_id)
    return None


# --- worker side --------------------------------------------------------------------------------------------------


def _fail(db: Session, pub: Publication, exc: PublishError, now) -> S:
    """Record a failed platform call the way publications.run_upload does for YouTube."""
    pub.claimed_by = pub.lease_until = None
    pub.last_error_kind = exc.kind
    pub.last_error = str(exc)
    if exc.outcome_unknown:
        pub.state = S.RECONCILIATION_REQUIRED
    elif exc.retryable and pub.attempts < MAX_ATTEMPTS:
        pub.state = S.APPROVED
        pub.next_attempt_at = now + timedelta(minutes=min(5 * 2 ** (pub.attempts - 1), 360))
    else:
        pub.state = S.FAILED
    pub.updated_at = utcnow()
    return pub.state


def _account_kwargs(platform: str, row: ChannelPlatformAccount) -> dict:
    if platform == "instagram":
        return {"account_id": row.account_id}
    if platform == "x":
        return {"handle": row.account_name}
    if platform == "linkedin":
        return {"author_urn": row.account_id}
    return {}


def run_upload(
    pub_id: uuid.UUID,
    worker: str,
    *,
    session_factory,
    signing_secret: str,
    make_publisher: Callable[..., publisher.Publisher] = publisher.publisher_for,
    now: Callable,
) -> S:
    """Post a social publication this worker claimed. Each state change commits in its own transaction."""
    with session_factory() as db:
        pub = db.get(Publication, pub_id)
        if pub is None or pub.state != S.UPLOADING or pub.claimed_by != worker:
            raise PublicationError("this worker does not hold the publication")
        platform = pub.platform
        path = Path(pub.artifact_path)
        row = account(db, pub.tenant_id, pub.channel_profile_id, platform)
        refusal = None
        if not path.is_file() or sha256_file(path) != pub.approved_artifact_sha256:
            refusal = ("artifact_changed", "the video file changed or disappeared after approval")
        elif (
            row is None
            or row.account_name != (pub.meta or {}).get("destination_account")
            or (
                "destination_account_id" in (pub.meta or {})
                and row.account_id != (pub.meta or {}).get("destination_account_id")
            )
        ):
            refusal = ("destination_changed", f"the {label(platform)} account for this channel changed after approval")
        elif blocked := scorecard.publication_block(
            get_settings().data_dir, pub.tenant_id, pub.job_id, pub.approved_artifact_sha256 or ""
        ):
            refusal = ("needs_review", blocked[:500])
        if refusal:
            pub.state = S.AWAITING_REVIEW
            pub.approved_metadata_version = pub.approved_artifact_sha256 = pub.approved_at = None
            pub.last_error_kind, pub.last_error = refusal
            pub.claimed_by = pub.lease_until = None
            pub.updated_at = utcnow()
            db.commit()
            return pub.state
        meta = metadata_of(pub)
        caption = caption_for(meta.title, meta.description, platform)
        video_privacy = privacy_for(platform, meta.privacy)
        try:
            token = open_token(signing_secret, row)
        except PublishError as exc:
            _fail(db, pub, exc, now())
            db.commit()
            return pub.state
        kwargs = _account_kwargs(platform, row)

    try:
        adapter = make_publisher(platform, token, **kwargs)
    except PublishError as exc:
        return _record_failure(session_factory, pub_id, exc, now)
    try:
        publish_id = adapter.publish(path, title=caption, privacy=video_privacy)
    except PublishError as exc:
        return _record_failure(session_factory, pub_id, exc, now)
    finally:
        adapter.close()
    with session_factory() as db:
        pub = db.get(Publication, pub_id, with_for_update=True)
        pub.external_video_id = publish_id
        pub.state = S.PROCESSING
        pub.claimed_by = pub.lease_until = None
        pub.last_error = pub.last_error_kind = None
        pub.updated_at = utcnow()
        db.commit()
        return pub.state


def _record_failure(session_factory, pub_id: uuid.UUID, exc: PublishError, now: Callable) -> S:
    with session_factory() as db:
        pub = db.get(Publication, pub_id, with_for_update=True)
        state = _fail(db, pub, exc, now())
        db.commit()
        return state


def poll(
    session_factory,
    signing_secret: str,
    *,
    make_publisher: Callable[..., publisher.Publisher] = publisher.publisher_for,
) -> dict[uuid.UUID, S]:
    """Ask each platform about its processing posts; record the ones that finished. Returns the changed states.

    A failed check only sets ``last_error`` and is asked again on the next pass; it never marks a post failed.
    """
    with session_factory() as db:
        ids = (
            db.execute(
                select(Publication.id)
                .where(
                    Publication.state == S.PROCESSING,
                    Publication.platform != YOUTUBE,
                    Publication.external_video_id.is_not(None),
                )
                .order_by(Publication.updated_at)
                .limit(_POLL_BATCH)
            )
            .scalars()
            .all()
        )
    changed: dict[uuid.UUID, S] = {}
    for pub_id in ids:
        with session_factory() as db:
            pub = db.get(Publication, pub_id, with_for_update=True)
            if pub is None or pub.state != S.PROCESSING:
                continue
            row = account(db, pub.tenant_id, pub.channel_profile_id, pub.platform)
            before = pub.state
            try:
                if row is None:
                    raise PublishError("the account for this channel was disconnected", kind="auth")
                adapter = make_publisher(
                    pub.platform, open_token(signing_secret, row), **_account_kwargs(pub.platform, row)
                )
                try:
                    status = adapter.status(pub.external_video_id)
                finally:
                    adapter.close()
            except PublishError as exc:
                pub.last_error_kind = exc.kind
                pub.last_error = f"{label(pub.platform)} status check failed: {exc}"
                pub.updated_at = utcnow()
                db.commit()
                continue
            if status.state == "published":
                pub.state = S.PUBLISHED
                pub.post_url = post_url(pub.platform, row.account_name, status)
                pub.last_error = pub.last_error_kind = None
            elif status.state == "failed":
                pub.state = S.FAILED
                pub.last_error_kind = "processing"
                reason = status.reason or "unknown reason"
                pub.last_error = f"{label(pub.platform)} did not publish the post: {reason}"
            pub.updated_at = utcnow()
            db.commit()
            if pub.state != before:
                changed[pub.id] = pub.state
    return changed
