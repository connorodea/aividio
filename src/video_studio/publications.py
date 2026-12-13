"""Publication records (VS-12-003): the durable intent to put one rendered video on one channel.

States (docs/PUBLICATIONS.md)::

    draft -> awaiting_review -> approved -> uploading -> processing -> scheduled | published
                     ^             |            |  \\
                     +-- edit -----+            |   +-> reconciliation_required -> processing | approved
                                                +-> failed (permanent) / approved again (retryable, with backoff)
    canceled: from draft, awaiting_review, approved, failed or reconciliation_required

Guarantees, and their limits:

* One live record per (channel, artifact checksum): a partial unique index, so a repeated request or a duplicate
  task delivery returns the existing record instead of creating a second one.
* Approval names the exact metadata version and artifact checksum. Any material edit bumps the version and drops
  the approval; a changed file on disk is refused at upload time.
* Workers claim with ``SELECT ... FOR UPDATE SKIP LOCKED`` and hold a lease. Two workers cannot claim one record.
* The resumable session URI is sealed and committed as soon as the uploader reports it, in its own transaction.
* When the outcome is unknown (the process died while uploading, or YouTube's answer was lost) the record goes to
  ``reconciliation_required`` and is never uploaded again automatically. ``reconcile`` asks YouTube about the saved
  session; only an operator can declare a video absent. This prevents silent duplicates; it is not exactly-once
  publishing, which a third-party API cannot give.
"""

import hashlib
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import publisher, scorecard, youtube
from video_studio.channels import WEEKDAYS, ChannelConfig, ChannelError, current_version, open_credential
from video_studio.config import get_settings
from video_studio.db import ChannelProfile, Publication, utcnow
from video_studio.db import PublicationState as S
from video_studio.tenant_secrets import SecretError

MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=30)
EDITABLE = {S.DRAFT, S.AWAITING_REVIEW, S.APPROVED, S.FAILED}
CANCELABLE = {S.DRAFT, S.AWAITING_REVIEW, S.APPROVED, S.FAILED, S.RECONCILIATION_REQUIRED}
ON_YOUTUBE = {S.PROCESSING, S.SCHEDULED, S.PUBLISHED}
YOUTUBE = "youtube"  # the platform value of records that go to YouTube (social.py handles the rest)


class PublicationError(ValueError):
    """The requested change is not allowed in the record's current state."""


class DuplicateIntent(PublicationError):
    def __init__(self, existing_id: uuid.UUID):
        super().__init__(f"a publication of this video to this channel already exists ({existing_id})")
        self.existing_id = existing_id


class Metadata(BaseModel):
    """What YouTube receives. Every field is material: changing any of them invalidates an approval."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=60)
    privacy: Literal["private", "unlisted", "public"] = "private"
    category_id: str = Field(default="22", pattern=r"^\d{1,3}$")
    kind: Literal["short", "video"] = "short"
    made_for_kids: bool = False
    contains_synthetic_media: bool = True


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# --- time ---------------------------------------------------------------------------------------------------------


def local_to_utc(day: date, at: time, tz_name: str) -> datetime:
    """A channel-local wall-clock time as UTC, with daylight-saving transitions handled explicitly.

    * A time that does not exist (the clock jumps from 02:00 to 03:00) moves forward by the size of the gap, so
      02:30 becomes 03:30 local. It is not silently moved backward or dropped.
    * A time that happens twice (the clock falls back) uses the first occurrence (fold=0), the earlier instant.
    """
    # PEP 495: fold=0 applies the offset in force before the transition. For a repeated time that is the first
    # occurrence; for a skipped time it lands the same distance past the jump (02:30 EST == 03:30 EDT).
    return datetime.combine(day, at).replace(tzinfo=ZoneInfo(tz_name), fold=0).astimezone(UTC)


def next_slots(config: ChannelConfig, after: datetime, count: int = 1) -> list[datetime]:
    """The next ``count`` cadence slots strictly after ``after`` (UTC), from the channel's days and local times."""
    cad = config.cadence
    if not cad.days or not cad.times:
        raise PublicationError("the channel has no cadence (days and times) to schedule from")
    tz = ZoneInfo(config.timezone)
    day = after.astimezone(tz).date() - timedelta(days=1)
    out: list[datetime] = []
    for _ in range(400):
        if WEEKDAYS[day.weekday()] in cad.days:
            for t in cad.times:
                slot = local_to_utc(day, time.fromisoformat(t), config.timezone)
                if slot > after and slot not in out:
                    out.append(slot)
                    if len(out) == count:
                        return out
        day += timedelta(days=1)
    return out


def rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- lifecycle ----------------------------------------------------------------------------------------------------


def _touch(pub: Publication) -> None:
    pub.updated_at = utcnow()


def _require(pub: Publication, allowed: set[S], action: str) -> None:
    if pub.state not in allowed:
        if pub.state in ON_YOUTUBE:
            if pub.platform != YOUTUBE:
                raise PublicationError(
                    f"cannot {action}: {publisher.PLATFORM_LABELS.get(pub.platform, pub.platform)} already holds "
                    f"this post "
                    f"({pub.external_video_id}); this record only tracks it."
                )
            raise PublicationError(
                f"cannot {action}: YouTube already holds this video ({pub.external_video_id}). Change or delete it "
                "in YouTube Studio; this record only tracks it."
            )
        raise PublicationError(f"cannot {action} a publication in state {pub.state.value}")


def owned(db: Session, tenant_id: uuid.UUID, pub_id: uuid.UUID) -> Publication | None:
    q = select(Publication).where(Publication.id == pub_id, Publication.tenant_id == tenant_id)
    return db.execute(q).scalar_one_or_none()


def default_metadata(
    config: ChannelConfig, title: str, description: str = "", tags: list[str] | None = None
) -> Metadata:
    """Metadata with the channel's disclosure settings applied. The notice text is the channel's own, never inferred."""
    from video_studio.metadata import DESCRIPTION_MAX, _trim_body, _utf8_len

    d = config.disclosures
    if d.description_notice and d.description_notice not in description:
        combined = f"{description}\n\n{d.description_notice}".strip()
        if len(description) <= DESCRIPTION_MAX < _utf8_len(combined):
            notice_cost = _utf8_len(d.description_notice)
            if "\n\n00:00 " in description:
                head, _, tail = description.rpartition("\n\n00:00 ")
                chapters = f"00:00 {tail}"
                budget = DESCRIPTION_MAX - _utf8_len(chapters) - notice_cost - 4
                trimmed = _trim_body(head, budget)
                combined = (
                    f"{trimmed}\n\n{chapters}\n\n{d.description_notice}"
                    if trimmed
                    else _trim_body(f"{chapters}\n\n{d.description_notice}", DESCRIPTION_MAX)
                )
            else:
                trimmed = _trim_body(description, DESCRIPTION_MAX - notice_cost - 2)
                combined = f"{trimmed}\n\n{d.description_notice}".strip()
        description = combined
    return Metadata(
        title=title,
        description=description,
        tags=tags or [],
        kind="short" if config.format == "short" else "video",
        made_for_kids=d.made_for_kids,
        contains_synthetic_media=d.synthetic_media,
    )


def create(
    db: Session,
    profile: ChannelProfile,
    artifact_path: Path,
    metadata: Metadata,
    *,
    job_id: uuid.UUID | None = None,
    publish_at: datetime | None = None,
    platform: str = YOUTUBE,
) -> Publication:
    """A draft publication. Raises DuplicateIntent if this file already has a live publication on this channel and
    platform. A social platform (social.SOCIAL_PLATFORMS) needs that platform's account connected to the channel."""
    artifact_path = Path(artifact_path)
    if not artifact_path.is_file() or artifact_path.stat().st_size == 0:
        raise PublicationError(f"video file missing or empty: {artifact_path.name}")
    from video_studio import social

    if platform not in social.ALL_PLATFORMS:
        raise PublicationError(f"unsupported platform: choose one of {', '.join(sorted(social.ALL_PLATFORMS))}")
    if platform == YOUTUBE:
        if profile.youtube_channel_id is None:
            raise PublicationError("set the channel profile's youtube_channel_id first")
        destination = {"destination_channel_id": profile.youtube_channel_id}
    else:
        destination = social.destination_meta(social.check_create(db, profile, platform, metadata.privacy))
    _check_schedule(metadata, publish_at, utcnow(), platform)
    version = current_version(db, profile)
    sha = sha256_file(artifact_path)
    pub = Publication(
        tenant_id=profile.tenant_id,
        channel_profile_id=profile.id,
        platform=platform,
        job_id=job_id,
        state=S.DRAFT,
        artifact_path=str(artifact_path),
        artifact_sha256=sha,
        meta={
            **metadata.model_dump(mode="json"),
            # Fixed at creation: an upload is refused if the profile now points somewhere else.
            **destination,
            "channel_version": version.version,
        },
        metadata_version=1,
        publish_at=publish_at,
        display_timezone=version.config.get("timezone", "UTC"),
        attempts=0,
    )
    try:
        with db.begin_nested():
            db.add(pub)
            db.flush()
    except IntegrityError:
        existing = db.execute(
            select(Publication.id).where(
                Publication.channel_profile_id == profile.id,
                Publication.platform == platform,
                Publication.artifact_sha256 == sha,
                Publication.state != S.CANCELED,
            )
        ).scalar_one_or_none()
        if existing is None:
            raise
        raise DuplicateIntent(existing) from None
    return pub


def _check_schedule(metadata: Metadata, publish_at: datetime | None, now: datetime, platform: str = YOUTUBE) -> None:
    if publish_at is None:
        return
    if publish_at.tzinfo is None:
        raise PublicationError("publish_at must include a timezone")
    if platform != YOUTUBE:
        # A social post waits in this queue until publish_at, then goes out at once: no platform-side schedule.
        return
    if metadata.privacy != "private":
        raise PublicationError("a scheduled publication must be private until publish_at (YouTube's rule)")
    if publish_at <= now:
        raise PublicationError("publish_at is in the past")


def metadata_of(pub: Publication) -> Metadata:
    return Metadata.model_validate({k: v for k, v in pub.meta.items() if k in Metadata.model_fields})


def submit(pub: Publication) -> None:
    _require(pub, {S.DRAFT}, "submit")
    pub.state = S.AWAITING_REVIEW
    _touch(pub)


def edit(
    pub: Publication, *, metadata: Metadata | None = None, publish_at: datetime | None = None, set_publish_at=False
) -> bool:
    """Apply an edit. Returns True when it was material: the version goes up and any approval is dropped."""
    _require(pub, EDITABLE, "edit")
    new_meta = metadata if metadata is not None else metadata_of(pub)
    new_at = publish_at if set_publish_at else pub.publish_at
    if pub.platform != YOUTUBE:
        from video_studio import social

        social.privacy_for(pub.platform, new_meta.privacy)
    _check_schedule(new_meta, new_at, utcnow(), pub.platform)
    changed = new_meta != metadata_of(pub) or new_at != pub.publish_at
    if not changed:
        return False
    pub.meta = {**pub.meta, **new_meta.model_dump(mode="json")}
    pub.publish_at = new_at
    pub.metadata_version += 1
    pub.approved_metadata_version = None
    pub.approved_artifact_sha256 = None
    pub.approved_at = None
    if pub.state in (S.APPROVED, S.FAILED):
        pub.state = S.AWAITING_REVIEW
    _touch(pub)
    return True


def approve(pub: Publication, metadata_version: int, artifact_sha256: str) -> None:
    """Approve exactly what the reviewer saw. A stale version or checksum is refused, not upgraded.

    Approval also needs an open quality gate: a passing scorecard for this exact file (VS-15-007)."""
    _require(pub, {S.AWAITING_REVIEW}, "approve")
    if metadata_version != pub.metadata_version:
        raise PublicationError(
            f"metadata changed since review (version {pub.metadata_version}, approved {metadata_version})"
        )
    if artifact_sha256 != pub.artifact_sha256:
        raise PublicationError("the video file is not the one that was reviewed")
    blocked = scorecard.publication_block(get_settings().data_dir, pub.tenant_id, pub.job_id, pub.artifact_sha256)
    if blocked:
        raise PublicationError(blocked)
    _check_schedule(metadata_of(pub), pub.publish_at, utcnow(), pub.platform)
    pub.approved_metadata_version = metadata_version
    pub.approved_artifact_sha256 = artifact_sha256
    pub.approved_at = utcnow()
    pub.state = S.APPROVED
    pub.next_attempt_at = None
    _touch(pub)


def cancel(pub: Publication) -> str:
    """Stop the publication. Returns a note on what canceling cannot undo."""
    _require(pub, CANCELABLE, "cancel")
    note = "canceled before upload; nothing was sent to YouTube"
    if pub.state == S.RECONCILIATION_REQUIRED:
        note = "canceled, but YouTube may already hold this video: check the channel"
    pub.state = S.CANCELED
    pub.claimed_by = None
    pub.lease_until = None
    _touch(pub)
    return note


# --- worker side --------------------------------------------------------------------------------------------------


def _due(now: datetime) -> tuple:
    return (
        Publication.state == S.APPROVED,
        Publication.approved_metadata_version == Publication.metadata_version,
        Publication.approved_artifact_sha256 == Publication.artifact_sha256,
        or_(Publication.next_attempt_at.is_(None), Publication.next_attempt_at <= now),
        # A social post's publish_at is when this queue sends it; YouTube's publish_at is YouTube's own schedule.
        or_(Publication.platform == YOUTUBE, Publication.publish_at.is_(None), Publication.publish_at <= now),
    )


def due_count(db: Session, now: datetime | None = None) -> int:
    """Approved publications a worker could claim right now (across tenants)."""
    return db.execute(select(func.count()).select_from(Publication).where(*_due(now or utcnow()))).scalar_one()


def claim_next(db: Session, worker: str, now: datetime | None = None) -> Publication | None:
    """Claim one approved publication that is due. Concurrent workers skip rows another worker has locked."""
    now = now or utcnow()
    q = (
        select(Publication)
        .where(*_due(now))
        .order_by(Publication.approved_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    pub = db.execute(q).scalar_one_or_none()
    if pub is None:
        return None
    pub.state = S.UPLOADING
    pub.attempts += 1
    pub.claimed_by = worker
    pub.lease_until = now + LEASE
    pub.last_error = None
    pub.last_error_kind = None
    _touch(pub)
    db.flush()
    return pub


def expire_leases(db: Session, now: datetime | None = None) -> list[uuid.UUID]:
    """Uploads whose worker stopped without reporting. YouTube may hold the video, so they need reconciliation."""
    now = now or utcnow()
    rows = (
        db.execute(
            select(Publication)
            .where(Publication.state == S.UPLOADING, Publication.lease_until < now)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    for pub in rows:
        pub.state = S.RECONCILIATION_REQUIRED
        pub.last_error = "the upload worker stopped before reporting a result"
        pub.last_error_kind = "worker_lost"
        pub.claimed_by = None
        pub.lease_until = None
        _touch(pub)
    db.flush()
    return [p.id for p in rows]


def run_upload(
    pub_id: uuid.UUID,
    worker: str,
    *,
    session_factory,
    signing_secret: str,
    credentials_for: Callable[[ChannelProfile], object],
    uploader=youtube.upload,
    now: Callable[[], datetime] = utcnow,
    make_publisher=None,
) -> S:
    """Upload a publication this worker claimed. Every state change commits in its own transaction, so a crash at
    any point leaves a record that says what is known."""
    from video_studio.tenant_secrets import seal

    with session_factory() as db:
        platform = db.execute(select(Publication.platform).where(Publication.id == pub_id)).scalar_one_or_none()
    if platform is not None and platform != YOUTUBE:
        from video_studio import social

        return social.run_upload(
            pub_id,
            worker,
            session_factory=session_factory,
            signing_secret=signing_secret,
            make_publisher=make_publisher or publisher.publisher_for,
            now=now,
        )
    with session_factory() as db:
        pub = db.get(Publication, pub_id)
        if pub is None or pub.state != S.UPLOADING or pub.claimed_by != worker:
            raise PublicationError("this worker does not hold the publication")
        profile = db.get(ChannelProfile, pub.channel_profile_id)
        path = Path(pub.artifact_path)
        refusal = None
        if pub.publish_at is not None and pub.publish_at <= now():
            refusal = ("schedule_passed", "publish_at passed before the upload started; choose a new time")
        elif not path.is_file() or sha256_file(path) != pub.approved_artifact_sha256:
            refusal = ("artifact_changed", "the video file changed or disappeared after approval")
        elif profile.youtube_channel_id != pub.meta.get("destination_channel_id"):
            refusal = ("destination_changed", "the channel profile now points at a different YouTube channel")
        elif blocked := scorecard.publication_block(
            get_settings().data_dir, pub.tenant_id, pub.job_id, pub.approved_artifact_sha256 or ""
        ):
            refusal = ("needs_review", blocked[:500])
        if refusal:
            pub.state = S.AWAITING_REVIEW
            pub.approved_metadata_version = pub.approved_artifact_sha256 = pub.approved_at = None
            pub.last_error_kind, pub.last_error = refusal
            pub.claimed_by = pub.lease_until = None
            _touch(pub)
            return pub.state
        meta = metadata_of(pub)
        body = youtube.build_metadata(
            meta.kind,
            meta.title,
            meta.description,
            meta.tags,
            privacy=meta.privacy,
            category_id=meta.category_id,
            made_for_kids=meta.made_for_kids,
            publish_at=rfc3339(pub.publish_at) if pub.publish_at else None,
            contains_synthetic_media=meta.contains_synthetic_media,
        )
        try:
            credentials = credentials_for(profile)
        except Exception as exc:
            pub.state = S.FAILED
            pub.last_error_kind = "auth"
            pub.last_error = f"no usable credential for this channel ({type(exc).__name__})"
            pub.claimed_by = pub.lease_until = None
            _touch(pub)
            return pub.state
        tenant_id = pub.tenant_id

    def on_session(uri: str) -> None:
        with session_factory() as s:
            row = s.get(Publication, pub_id, with_for_update=True)
            if row is not None and row.claimed_by == worker:
                row.upload_session_sealed = seal(signing_secret, tenant_id, uri)
                _touch(row)

    try:
        video_id = uploader(credentials, path, body, on_session=on_session)
    except youtube.PublishError as exc:
        with session_factory() as db:
            pub = db.get(Publication, pub_id, with_for_update=True)
            pub.claimed_by = pub.lease_until = None
            pub.last_error_kind = exc.kind
            pub.last_error = str(exc)
            if exc.outcome_unknown:
                pub.state = S.RECONCILIATION_REQUIRED
            elif exc.retryable and pub.attempts < MAX_ATTEMPTS:
                pub.state = S.APPROVED
                pub.next_attempt_at = now() + timedelta(minutes=min(5 * 2 ** (pub.attempts - 1), 360))
                if exc.kind == "quota":  # YouTube quotas reset daily (Pacific midnight); do not hammer them.
                    pub.next_attempt_at = now() + timedelta(hours=6)
            else:
                pub.state = S.FAILED
            _touch(pub)
            return pub.state
    with session_factory() as db:
        pub = db.get(Publication, pub_id, with_for_update=True)
        pub.external_video_id = video_id
        pub.state = S.PROCESSING
        pub.claimed_by = pub.lease_until = None
        _touch(pub)
        return pub.state


def channel_credentials(signing_secret: str) -> Callable[[ChannelProfile], object]:
    """Credentials for a channel profile from its own bound credential, never from a shared token file."""

    def credentials_for(profile: ChannelProfile):
        return youtube.credentials_from(open_credential(signing_secret, profile))

    return credentials_for


def publish_due(
    session_factory,
    signing_secret: str,
    *,
    worker: str | None = None,
    credentials_for: Callable[[ChannelProfile], object] | None = None,
    uploader=youtube.upload,
    now: Callable[[], datetime] = utcnow,
    make_publisher=None,
) -> tuple[uuid.UUID, S] | None:
    """Claim one due publication and upload it; None when nothing is due.

    The claim commits before any upload starts, under a token unique to this call, so duplicate task deliveries
    claim different records (or nothing) and never upload the same record twice. A call that dies after its claim
    leaves the lease to ``expire_leases``, which sends the record to reconciliation instead of a second upload.
    """
    worker = worker or f"publish-{uuid.uuid4().hex}"
    with session_factory() as db:
        pub = claim_next(db, worker, now())
        pub_id = pub.id if pub is not None else None
    if pub_id is None:
        return None
    state = run_upload(
        pub_id,
        worker,
        session_factory=session_factory,
        signing_secret=signing_secret,
        credentials_for=credentials_for or channel_credentials(signing_secret),
        uploader=uploader,
        now=now,
        make_publisher=make_publisher,
    )
    return pub_id, state


# --- after the upload ---------------------------------------------------------------------------------------------


def record_processing(pub: Publication, resource: dict | None) -> S:
    """Apply a videos.list result (part=status,processingDetails). The video is ready only once processed."""
    _require(pub, {S.PROCESSING}, "record processing for")
    if resource is None:
        pub.state = S.RECONCILIATION_REQUIRED
        pub.last_error_kind = "video_missing"
        pub.last_error = f"YouTube no longer lists video {pub.external_video_id}"
        _touch(pub)
        return pub.state
    status = resource.get("status") or {}
    upload_status = status.get("uploadStatus")
    if upload_status in ("failed", "rejected", "deleted"):
        reason = status.get("failureReason") or status.get("rejectionReason") or upload_status
        pub.state = S.FAILED
        pub.last_error_kind = "processing"
        pub.last_error = f"YouTube {upload_status} the video: {reason}"
    elif upload_status == "processed":
        pub.state = S.SCHEDULED if status.get("publishAt") else S.PUBLISHED
    _touch(pub)
    return pub.state


def record_schedule(pub: Publication, resource: dict | None) -> S:
    """A scheduled video whose publishAt has passed: published once YouTube reports it public."""
    _require(pub, {S.SCHEDULED}, "record the schedule of")
    if resource is None:
        pub.state = S.RECONCILIATION_REQUIRED
        pub.last_error_kind = "video_missing"
        pub.last_error = f"YouTube no longer lists video {pub.external_video_id}"
    elif (resource.get("status") or {}).get("privacyStatus") == "public":
        pub.state = S.PUBLISHED
    _touch(pub)
    return pub.state


def poll_youtube(
    session_factory,
    signing_secret: str,
    *,
    credentials_for: Callable[[ChannelProfile], object] | None = None,
    status_for=youtube.video_status,
    now: Callable[[], datetime] = utcnow,
) -> dict[uuid.UUID, S]:
    """Ask YouTube about videos still processing and scheduled videos whose time has come; return changed states.

    One videos.list call (1 quota unit) per channel and pass. A channel whose check fails keeps its records as they
    were, with ``last_error`` set, and is asked again on the next pass; a failed call never marks a video missing.
    """
    credentials_for = credentials_for or channel_credentials(signing_secret)
    moment = now()
    watching = (Publication.platform == YOUTUBE) & or_(
        Publication.state == S.PROCESSING,
        (Publication.state == S.SCHEDULED) & (Publication.publish_at <= moment),
    )
    with session_factory() as db:
        channel_ids = (
            db.execute(
                select(Publication.channel_profile_id)
                .where(watching, Publication.external_video_id.is_not(None))
                .distinct()
            )
            .scalars()
            .all()
        )
    changed: dict[uuid.UUID, S] = {}
    for channel_id in channel_ids:
        with session_factory() as db:
            rows = (
                db.execute(
                    select(Publication)
                    .where(
                        watching,
                        Publication.channel_profile_id == channel_id,
                        Publication.external_video_id.is_not(None),
                    )
                    .order_by(Publication.updated_at)
                    .limit(50)
                    .with_for_update(skip_locked=True)
                )
                .scalars()
                .all()
            )
            if not rows:
                continue
            try:
                resources = status_for(
                    credentials_for(db.get(ChannelProfile, channel_id)), [r.external_video_id for r in rows]
                )
            except (youtube.PublishError, ChannelError, SecretError) as exc:
                for r in rows:
                    r.last_error_kind = getattr(exc, "kind", "auth")
                    r.last_error = f"YouTube status check failed: {exc}"
                    _touch(r)
                continue
            for r in rows:
                before = r.state
                r.last_error = r.last_error_kind = None
                resource = resources.get(r.external_video_id)
                after = record_processing(r, resource) if before == S.PROCESSING else record_schedule(r, resource)
                if after != before:
                    changed[r.id] = after
    return changed


def reconcile(pub: Publication, signing_secret: str, probe=youtube.probe_session) -> S:
    """Settle an unknown outcome from YouTube's own records. Never uploads anything.

    complete -> processing with the real video id; incomplete -> approved (a resumable upload creates the video only
    when the last byte arrives, so nothing exists yet); gone or no saved session -> stays, an operator decides.
    """
    from video_studio.tenant_secrets import open_

    _require(pub, {S.RECONCILIATION_REQUIRED}, "reconcile")
    if pub.external_video_id:
        pub.state = S.PROCESSING
        _touch(pub)
        return pub.state
    if not pub.upload_session_sealed:
        pub.last_error = "no upload session was saved; check the channel, then resolve by hand"
        _touch(pub)
        return pub.state
    uri = open_(signing_secret, pub.tenant_id, pub.upload_session_sealed)
    size = Path(pub.artifact_path).stat().st_size
    outcome, video_id = probe(uri, size)
    if outcome == "complete":
        pub.external_video_id = video_id
        pub.state = S.PROCESSING
    elif outcome == "incomplete":
        pub.state = S.APPROVED
        pub.upload_session_sealed = None
        pub.next_attempt_at = None
    else:
        pub.last_error = "the upload session expired; check the channel, then resolve by hand"
    _touch(pub)
    return pub.state


def resolve(pub: Publication, *, video_id: str | None = None, confirmed_absent: bool = False) -> S:
    """An operator's answer after checking the channel: the video is there (give its id) or it is not."""
    _require(pub, {S.RECONCILIATION_REQUIRED}, "resolve")
    if (video_id is None) == (not confirmed_absent):
        raise PublicationError("give either the video id found on the channel or confirmed_absent=True")
    if video_id is not None:
        pub.external_video_id = video_id
        pub.state = S.PROCESSING
    else:
        pub.state = S.APPROVED
        pub.upload_session_sealed = None
        pub.next_attempt_at = None
    pub.last_error = None
    pub.last_error_kind = None
    _touch(pub)
    return pub.state
