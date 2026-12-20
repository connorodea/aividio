import enum
import hashlib
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from functools import lru_cache

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from video_studio.config import get_settings

API_KEY_PREFIX = "vs_"


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    # Named constraints: Alembic cannot drop an unnamed constraint on downgrade.
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}


BILLING_STATUSES = frozenset({"pending_payment", "active", "past_due", "cancelled"})
TEAM_ROLES = ("owner", "editor", "viewer")
TEAM_ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}
TEAM_INVITE_STATUSES = frozenset({"pending", "accepted", "revoked"})


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    plan: Mapped[str] = mapped_column(String(32), default="free", server_default="free")
    billing_status: Mapped[str] = mapped_column(String(24), default="active", server_default="active")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    # The subscription that set `plan`, and the Stripe `created` time of that event: older or
    # foreign subscription events must not overwrite a newer state.
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255))
    # When that subscription was created (Stripe's object `created`): a different subscription may take over
    # only if created later (or in the same second once the tenant is already on `free`).
    stripe_subscription_created: Mapped[int | None] = mapped_column(BigInteger)
    plan_event_created: Mapped[int | None] = mapped_column(BigInteger)
    polar_customer_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    polar_subscription_id: Mapped[str | None] = mapped_column(String(255))
    youtube_data_api_key_sealed: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CreativeElementRevision(Base):
    """A publish-once creative design revision within a tenant library."""

    __tablename__ = "creative_element_revisions"
    __table_args__ = (CheckConstraint("revision > 0", name="valid_revision"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    library_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    design_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    manifest: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))


class StripeEvent(Base):
    """Stripe webhook event ids already handled; Stripe retries and replays deliver duplicates."""

    __tablename__ = "stripe_events"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FishWebhookEvent(Base):
    """Fish Audio webhook event ids already handled. Deliveries repeat across workers and restarts, so the set lives in
    the database, not in a process cache."""

    __tablename__ = "fish_webhook_events"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StripeSubscription(Base):
    """Per-tenant Stripe subscription ordering and terminal-cancellation state."""

    __tablename__ = "stripe_subscriptions"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    last_event_created: Mapped[int] = mapped_column(BigInteger)
    terminal: Mapped[bool] = mapped_column(Boolean, default=False)


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(16), default="owner", server_default="owner")
    stage_webhooks: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    """Self-serve user account bound to a tenant workspace."""

    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(16), default="owner", server_default="owner")
    password_hash: Mapped[str] = mapped_column(Text)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class UserSession(Base):
    """Server-side browser session token (only its SHA-256 is stored)."""

    __tablename__ = "user_sessions"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_keys.id", ondelete="CASCADE"), index=True)
    auth_method: Mapped[str] = mapped_column(String(24), default="password", server_default="password")
    user_agent: Mapped[str | None] = mapped_column(String(255))
    ip_address: Mapped[str | None] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkspaceMembership(Base):
    """Per-tenant team membership assigning a user an owner, editor, or viewer role."""

    __tablename__ = "workspace_memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_workspace_memberships_tenant_user"),
        CheckConstraint("role IN ('owner', 'editor', 'viewer')", name="valid_role"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16), default="viewer", server_default="viewer")
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TeamInvite(Base):
    """Single-use expiring email invitation to join a tenant workspace with a specific role."""

    __tablename__ = "team_invites"
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'editor', 'viewer')", name="valid_role"),
        CheckConstraint("status IN ('pending', 'accepted', 'revoked')", name="valid_status"),
        Index("ix_team_invites_tenant_email", "tenant_id", "email"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(16), default="editor", server_default="editor")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OidcProvider(Base):
    """Per-tenant OIDC SSO configuration (business plan only; client_secret is sealed at rest)."""

    __tablename__ = "oidc_providers"
    __table_args__ = (CheckConstraint("default_role IN ('owner', 'editor', 'viewer')", name="valid_default_role"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), unique=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    issuer: Mapped[str] = mapped_column(String(512))
    client_id: Mapped[str] = mapped_column(String(255))
    client_secret_sealed: Mapped[str | None] = mapped_column(Text)
    authorization_endpoint: Mapped[str | None] = mapped_column(String(512))
    token_endpoint: Mapped[str | None] = mapped_column(String(512))
    jwks_uri: Mapped[str | None] = mapped_column(String(512))
    userinfo_endpoint: Mapped[str | None] = mapped_column(String(512))
    scopes: Mapped[str] = mapped_column(
        String(255), default="openid email profile", server_default="openid email profile"
    )
    allowed_domains: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=list)
    default_role: Mapped[str] = mapped_column(String(16), default="viewer", server_default="viewer")
    auto_provision: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OidcAuthState(Base):
    """Short-lived single-use PKCE + state + nonce record for OIDC login callbacks."""

    __tablename__ = "oidc_auth_states"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    nonce: Mapped[str] = mapped_column(String(128))
    code_verifier: Mapped[str] = mapped_column(String(128))
    redirect_uri: Mapped[str] = mapped_column(String(512))
    return_to: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserOidcIdentity(Base):
    """Binds a tenant + OIDC (issuer, subject) pair to a Video Studio user account."""

    __tablename__ = "user_oidc_identities"
    __table_args__ = (
        UniqueConstraint("tenant_id", "issuer", "subject", name="uq_user_oidc_identities_tenant_iss_sub"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    issuer: Mapped[str] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuthToken(Base):
    """Single-use expiring token for email verification or password reset (SHA-256 stored)."""

    __tablename__ = "auth_tokens"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(32))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LlmCall(Base):
    """One paid LLM call made for a tenant by POST /v1/scripts or POST /v1/research (UPS-694).

    Written before the call and never removed, so a call that fails still counts against the plan's monthly budget."""

    __tablename__ = "llm_calls"
    __table_args__ = (Index("ix_llm_calls_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))  # "script" or "research"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (UniqueConstraint("tenant_id", "creative_key", name="uq_batches_tenant_creative_key"),)
    creative_key: Mapped[str | None] = mapped_column(String(128))
    # The submitted digest and one immutable job ID (or rejected row) per input row.
    creative_request: Mapped[dict | None] = mapped_column(JSON)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    template: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Experiment(Base):
    __tablename__ = "experiments"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    topic: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ExperimentVariant(Base):
    __tablename__ = "experiment_variants"
    experiment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("experiments.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(1), primary_key=True)
    template: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))


class ExperimentObservation(Base):
    __tablename__ = "experiment_observations"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    experiment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("experiments.id", ondelete="CASCADE"), index=True)
    variant: Mapped[str] = mapped_column(String(1))
    impressions: Mapped[int] = mapped_column(Integer)
    views: Mapped[int] = mapped_column(Integer)
    watch_seconds: Mapped[float] = mapped_column()
    likes: Mapped[int] = mapped_column(Integer)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UploadStatus(enum.StrEnum):
    PENDING = "pending"  # receiving chunks
    COMPLETING = "completing"  # all bytes received; the content check is running (no row lock held)
    READY = "ready"  # checked and usable as a job source
    REJECTED = "rejected"  # failed the content check; file deleted
    DELETED = "deleted"  # removed by the user or by a job purge


class Upload(Base):
    """A source video uploaded by a tenant. The file lives at ingest.source_path(); nothing user-named on disk."""

    __tablename__ = "uploads"
    __table_args__ = (Index("ix_uploads_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    received_bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    status: Mapped[UploadStatus] = mapped_column(
        Enum(UploadStatus, name="upload_status", values_callable=lambda e: [m.value for m in e]),
        default=UploadStatus.PENDING,
    )
    error: Mapped[str | None] = mapped_column(Text)
    container: Mapped[str | None] = mapped_column(String(16))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    has_audio: Mapped[bool | None] = mapped_column(Boolean)
    sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CaptionFont(Base):
    """A TTF/OTF font a tenant uploaded for its captions. The file lives at fonts.font_path(); nothing user-named on
    disk. `license_attestation` is the uploader's statement that they may use the font in videos."""

    __tablename__ = "caption_fonts"
    __table_args__ = (Index("ix_caption_fonts_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    filename: Mapped[str] = mapped_column(String(200))
    format: Mapped[str] = mapped_column(String(8))
    family: Mapped[str] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    license_attestation: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Draft(Base):
    """A script waiting for review. Rendering it makes an ordinary custom-script job, so quota is charged only then."""

    __tablename__ = "drafts"
    __table_args__ = (Index("ix_drafts_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    topic: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(500))
    script: Mapped[str] = mapped_column(Text)
    style: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32))
    # Part of the job's idempotency key: one job per attempt; a failed or cancelled job frees the next attempt.
    render_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_drafts_job_id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class DialogueScript(Base):
    """Multi-speaker podcast/dialogue or AI news script (VS-10-011).

    Holds per-speaker voices, ordered turns, optional news sources, and the source-citing description.
    Quota is charged only when rendered into a Job.
    """

    __tablename__ = "dialogue_scripts"
    __table_args__ = (Index("ix_dialogue_scripts_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(16), default="dialogue", server_default="dialogue")
    topic: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(500))
    speakers: Mapped[list[dict]] = mapped_column(JSON)
    turns: Mapped[list[dict]] = mapped_column(JSON)
    sources: Mapped[list[dict]] = mapped_column(JSON)
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    provider: Mapped[str] = mapped_column(String(32), default="custom", server_default="custom")
    render_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_dialogue_scripts_job_id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_jobs_tenant_idempotency"),
        UniqueConstraint("agent_run_id", name="uq_jobs_agent_run"),
        Index("ix_jobs_tenant_created", "tenant_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    topic: Mapped[str] = mapped_column(String(500))
    template: Mapped[str] = mapped_column(String(32), default="bold", server_default="bold")
    # "video" is a topic or caption job; the other kinds are studio jobs (video_studio.studio.jobs), named there.
    kind: Mapped[str] = mapped_column(String(24), default="video", server_default="video")
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("batches.id", ondelete="SET NULL"), index=True)
    # One durable delivery record per native editing turn submitted through the public job API.
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL", name="fk_jobs_agent_run")
    )
    source_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_jobs_source_job_id")
    )
    # Set for caption jobs made from an uploaded video; `options` holds that job's CaptionOptions.
    source_upload_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploads.id", ondelete="SET NULL", name="fk_jobs_source_upload_id"), index=True
    )
    options: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status", values_callable=lambda e: [m.value for m in e]),
        default=JobStatus.QUEUED,
        index=True,
    )
    stage: Mapped[str | None] = mapped_column(String(32))
    progress: Mapped[float] = mapped_column(default=0.0, server_default="0")
    detail: Mapped[str | None] = mapped_column(String(160))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the user confirmed they downloaded the video and its files were deleted from the server.
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The channel profile this job was made for; options["channel"] records which version (channels.job_snapshot).
    channel_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL", name="fk_jobs_channel_profile_id"), index=True
    )


class ChannelProfile(Base):
    """One YouTube channel a tenant runs (docs/CHANNELS.md). The editable settings live in versions."""

    __tablename__ = "channel_profiles"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_channel_profiles_tenant_slug"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    slug: Mapped[str] = mapped_column(String(48))
    name: Mapped[str] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(Integer, default=1)
    # The external channel this profile publishes to ("UC..."), and the channel the sealed credential was
    # verified against. They must match before the credential is used.
    youtube_channel_id: Mapped[str | None] = mapped_column(String(24))
    credential_sealed: Mapped[str | None] = mapped_column(Text)
    credential_channel_id: Mapped[str | None] = mapped_column(String(24))
    credential_bound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    style_bible_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChannelProfileVersion(Base):
    """An immutable copy of a profile's settings. Rows are only ever added."""

    __tablename__ = "channel_profile_versions"
    profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    config: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Preset(Base):
    """A saved set of job settings (kind "preset") or a client's look (kind "brand_kit"); see video_studio.presets."""

    __tablename__ = "presets"
    __table_args__ = (UniqueConstraint("tenant_id", "kind", "name", name="uq_presets_tenant_kind_name"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(100))
    config: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookSecret(Base):
    """The tenant's webhook signing secret, sealed by tenant_secrets. The worker needs the plaintext to sign."""

    __tablename__ = "webhook_secrets"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    sealed: Mapped[str] = mapped_column(Text)
    stage_events: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookDelivery(Base):
    """One job's completion callback. Stored with the job, sent once the job is terminal (video_studio.webhooks)."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), unique=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(String(2048))
    descript_target: Mapped[str | None] = mapped_column(Text)
    stage_events: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_status_code: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(String(200))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookEventDelivery(Base):
    """An opt-in mid-job webhook event (such as job.stage), delivered through the signed webhook path."""

    __tablename__ = "webhook_event_deliveries"
    __table_args__ = (Index("ix_webhook_event_deliveries_due", "status", "next_attempt_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(String(2048))
    event: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_status_code: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(String(200))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VoiceboxConnection(Base):
    """A tenant's own Voicebox server (docs/VOICEBOX.md). One per tenant; the token is sealed by tenant_secrets."""

    __tablename__ = "voicebox_connections"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    base_url: Mapped[str] = mapped_column(String(2048))
    token_sealed: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformConnection(Base):
    """A tenant's sealed credential for one publishing platform other than YouTube (UPS-683). tenant_secrets uses the
    tenant id as associated data, so a row copied to another tenant does not open."""

    __tablename__ = "platform_connections"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    token_sealed: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChannelPlatformAccount(Base):
    """A tenant channel's own account on a social platform (TikTok, Instagram Reels), with its sealed access token.

    One row per (channel profile, platform). tenant_secrets seals the token with the tenant id as associated data, and
    every read filters on tenant_id, so another tenant's key cannot open it (docs/PUBLICATIONS.md, "Social platforms").
    """

    __tablename__ = "channel_platform_accounts"
    channel_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    # The public handle (TikTok @name, Instagram username); it builds the TikTok post URL.
    account_name: Mapped[str] = mapped_column(String(64))
    # Instagram's business account id (the media endpoints need it); TikTok does not use it.
    account_id: Mapped[str | None] = mapped_column(String(64))
    token_sealed: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PublicationState(enum.StrEnum):
    """Lifecycle of one publication (docs/PUBLICATIONS.md)."""

    DRAFT = "draft"
    AWAITING_REVIEW = "awaiting_review"
    APPROVED = "approved"
    UPLOADING = "uploading"
    PROCESSING = "processing"
    SCHEDULED = "scheduled"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELED = "canceled"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class Publication(Base):
    """The intent to put one rendered video on one channel, and everything known about that attempt.

    The partial unique index allows one live (not canceled) publication per channel and artifact checksum, so a
    duplicate request or a duplicate task delivery cannot create a second record for the same intent.
    """

    __tablename__ = "publications"
    __table_args__ = (
        Index(
            "uq_publications_live_intent",
            "channel_profile_id",
            "platform",
            "artifact_sha256",
            unique=True,
            postgresql_where=text("state <> 'canceled'"),
        ),
        Index("ix_publications_tenant_created", "tenant_id", "created_at"),
        Index("ix_publications_state_next", "state", "next_attempt_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="RESTRICT", name="fk_publications_channel_profile_id")
    )
    # "youtube" (the original path) or a social platform from publishing_platforms (social.py).
    platform: Mapped[str] = mapped_column(String(32), default="youtube", server_default="youtube")
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_publications_job_id"), index=True
    )
    state: Mapped[PublicationState] = mapped_column(
        Enum(PublicationState, name="publication_state", values_callable=lambda e: [m.value for m in e]),
        default=PublicationState.DRAFT,
    )
    artifact_path: Mapped[str] = mapped_column(String(1024))
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    # Title, description, tags, privacy and disclosures as they will be sent. Every material edit bumps the version.
    meta: Mapped[dict] = mapped_column("metadata", JSON)
    metadata_version: Mapped[int] = mapped_column(Integer, default=1)
    # UTC. None means "publish when processing finishes" (privacy from the metadata); set means YouTube publishAt.
    publish_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The channel's IANA timezone when the publication was planned, for display and DST explanations.
    display_timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    approved_metadata_version: Mapped[int | None] = mapped_column(Integer)
    approved_artifact_sha256: Mapped[str | None] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Resumable upload session URI, sealed with tenant_secrets: it accepts bytes without OAuth.
    upload_session_sealed: Mapped[str | None] = mapped_column(Text)
    # YouTube's video id, or a social platform's post id (TikTok publish id, Instagram media id).
    external_video_id: Mapped[str | None] = mapped_column(String(128))
    # Where the post lives, once the platform says so (YouTube has its own watch URL and leaves this empty).
    post_url: Mapped[str | None] = mapped_column(String(512))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(String(128))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_error_kind: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentConversation(Base):
    """A tenant's chat with the agent (docs/AGENT.md)."""

    __tablename__ = "agent_conversations"
    __table_args__ = (Index("ix_agent_conversations_tenant", "tenant_id", "updated_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    # Historical scope survives project removal. The migration forbids changing this UUID after creation.
    project_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    title: Mapped[str | None] = mapped_column(String(200))
    # Tools the user allowed here that need a grant (agent/tools.py). Set only by the API, never by the model.
    granted_tools: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # Tool name to "ask" or "check_first"; a tool not listed is "auto". Set only by the API, never by the model.
    tool_modes: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    # check_first tools the user has said yes to here. Changing tool_modes clears this.
    approved_tools: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentMessage(Base):
    """One message in Anthropic's shape: `content` is a list of text, tool_use or tool_result blocks."""

    __tablename__ = "agent_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "seq"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentRun(Base):
    """One user message and every model call and tool call it caused. Costs are summed from agent_ledger."""

    __tablename__ = "agent_runs"
    __table_args__ = (Index("ix_agent_runs_conversation", "conversation_id", "started_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(String(200))
    model: Mapped[str] = mapped_column(String(100))
    tool_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # While status is waiting: the model turn that wants an answer. It joins the history only once it is answered, so
    # stored history never has a tool_use without its result.
    pending: Mapped[dict | None] = mapped_column(JSON)
    # Set when the user asks this run to stop; it stops at its next step.
    interrupted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the user said to this run while it works, until it reads the words before its next model call.
    steers: Mapped[list | None] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentEvent(Base):
    """What happened in a conversation, in order, for anyone following it (docs/AGENT.md#sessions). seq is given under
    the conversation's row lock, so it is commit order. It holds no tool input or result: those stay in agent_actions
    and agent_messages, which have their own rules."""

    __tablename__ = "agent_events"
    __table_args__ = (UniqueConstraint("conversation_id", "seq", name="uq_agent_events_seq"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentSchedule(Base):
    """A prompt the agent runs at the times a cron expression names, in the schedule's time zone (docs/AGENT.md).

    active: due times are dispatched. paused: nothing is dispatched; pause_reason says why when the server did it.
    cancelled: final. granted_tools and the limits are chosen when it is created and apply to every occurrence.

    mode cron: next_run_at comes from `cron`. mode continuous: `cron` is empty, the next run is delay_seconds after the
    last one ended, and at runs_done == max_runs the status becomes finished, which is final."""

    __tablename__ = "agent_schedules"
    __table_args__ = (
        Index("ix_agent_schedules_tenant", "tenant_id", "created_at"),
        Index("ix_agent_schedules_due", "status", "next_run_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    prompt: Mapped[str] = mapped_column(Text)
    cron: Mapped[str] = mapped_column(String(100))
    time_zone: Mapped[str] = mapped_column(String(64))
    missed_policy: Mapped[str] = mapped_column(String(16))
    mode: Mapped[str] = mapped_column(String(16), default="cron", server_default="cron")
    delay_seconds: Mapped[int | None] = mapped_column(Integer)
    max_runs: Mapped[int | None] = mapped_column(Integer)
    runs_done: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    pause_reason: Mapped[str | None] = mapped_column(String(200))
    granted_tools: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    max_usd_per_run: Mapped[float | None] = mapped_column(Float)
    max_paid_actions: Mapped[int | None] = mapped_column(Integer)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentOccurrence(Base):
    """One due time of a schedule. (schedule_id, scheduled_for) is its key, so a time can never be dispatched twice.

    queued: waiting for a worker. running: a worker holds it until lease_until. Then succeeded, failed or stopped from
    its run; missed or skipped (no run was made); cancelled (paused or cancelled before it started); lost (the worker
    died, or no worker took it)."""

    __tablename__ = "agent_occurrences"
    __table_args__ = (
        UniqueConstraint("schedule_id", "scheduled_for"),
        Index("ix_agent_occurrences_open", "status", "lease_until"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_schedules.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(String(200))
    sends: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_conversations.id", ondelete="SET NULL"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentOutcome(Base):
    """A finished video checked against a brief, and sent back for revision up to max_revisions times
    (video_studio.agent.outcomes). `job_id` is the video being checked now; `passes` has every check so far.

    watching: its job has not finished. revising: a revision is due. revision_running: a run is making the next video.
    passed, failed, cancelled, unverifiable: closed; `reason` says why."""

    __tablename__ = "agent_outcomes"
    __table_args__ = (
        Index("ix_agent_outcomes_open", "status", "lease_until"),
        Index("ix_agent_outcomes_conversation", "conversation_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    revision_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    brief: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="watching")
    reason: Mapped[str | None] = mapped_column(String(200))
    revisions: Mapped[int] = mapped_column(Integer, default=0)
    max_revisions: Mapped[int] = mapped_column(Integer)
    passes: Mapped[list] = mapped_column(JSON, default=list)
    sends: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentAlert(Base):
    """The server stopped a schedule. Nobody watches an unattended run, so this waits until the owner reads it."""

    __tablename__ = "agent_alerts"
    __table_args__ = (Index("ix_agent_alerts_tenant", "tenant_id", "read_at", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_schedules.id", ondelete="CASCADE"))
    schedule_name: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentAction(Base):
    """One tool call the model asked for, whatever became of it. `arguments` keeps ids, numbers and known option words;
    other text is reduced to its length, so no credential can land here.

    started: the action began, and stays this way if the worker died during it. ok: it ran. refused: the route said
    no (status_code). denied: it needs a grant. invalid: bad arguments. unknown_tool: no such tool. failed: server
    error."""

    __tablename__ = "agent_actions"
    __table_args__ = (Index("ix_agent_actions_conversation", "conversation_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    tool: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    status_code: Mapped[int | None] = mapped_column(Integer)
    arguments: Mapped[dict | None] = mapped_column(JSON)
    tool_use_id: Mapped[str | None] = mapped_column(String(200))
    # The job a paid tool started. Its provider cost is on the job.
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_agent_actions_job_id"), index=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("batches.id", ondelete="SET NULL", name="fk_agent_actions_batch_id"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentNote(Base):
    """Something the agent keeps for this tenant across conversations (docs/AGENT.md#memory). `source` says who wrote
    it: the user through the API, or the model, in which case `run_id` is the run that did."""

    __tablename__ = "agent_notes"
    __table_args__ = (UniqueConstraint("tenant_id", "text", name="uq_agent_notes_tenant_text"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    text: Mapped[str] = mapped_column(String(300))
    source: Mapped[str] = mapped_column(String(10))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentLedgerEntry(Base):
    """One paid call's reservation and charge, in millionths of a dollar. Outlives its tenant, run, and job.

    Shared by conversational agent calls (`entry_kind="agent"`) and job/director/media provider calls
    (`entry_kind="provider"`): no parallel cost table.

    reserved: written before the call leaves this process. settled: provider usage/charge is known, or reconciled
    (operator notes start with "reconciled:"). released: provider refused the call before billing, so 0 was charged.
    uncertain: outcome is unknown, so reserved_micros keeps counting fail-closed until reconciled."""

    __tablename__ = "agent_ledger"
    __table_args__ = (
        Index("ix_agent_ledger_created", "created_at"),
        Index("ix_agent_ledger_run", "run_id"),
        Index("ix_agent_ledger_job", "job_id", "created_at"),
        Index("ix_agent_ledger_tenant_kind_created", "tenant_id", "entry_kind", "created_at"),
        Index(
            "uq_agent_ledger_tenant_idempotency",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tenants.id", ondelete="SET NULL"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_agent_ledger_job_id")
    )
    entry_kind: Mapped[str] = mapped_column(String(24), default="agent", server_default="agent")
    state: Mapped[str] = mapped_column(String(16), default="reserved", server_default="reserved")
    provider: Mapped[str | None] = mapped_column(String(48))
    operation: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str | None] = mapped_column(String(160))
    input_hash: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(100))
    price_version: Mapped[str] = mapped_column(String(64))
    reserved_micros: Mapped[int] = mapped_column(BigInteger)
    actual_micros: Mapped[int | None] = mapped_column(BigInteger)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    provider_message_id: Mapped[str | None] = mapped_column(String(100))
    provider_request_id: Mapped[str | None] = mapped_column(String(160))
    provider_meta: Mapped[dict | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    note: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioProject(Base):
    """One editable piece of media: a ready upload (or a finished animated video) with its transcript and edit list.

    `edl` is the current cut (video_studio.edit_ops.Edl as JSON, source ranges in play order); null means the whole
    source, untouched. Every change is a StudioEdit row, so `undo` can put the previous cut back. `spec` keeps the
    production spec of an animated video, for reference."""

    __tablename__ = "studio_projects"
    __table_args__ = (Index("ix_studio_projects_tenant", "tenant_id", "folder", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    folder: Mapped[str] = mapped_column(String(200), default="/", server_default="/")
    kind: Mapped[str] = mapped_column(String(16), default="media", server_default="media")
    upload_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("uploads.id", ondelete="SET NULL"), index=True)
    source_job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    transcript: Mapped[dict | None] = mapped_column(JSON)
    editorial_markers: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
    )
    edl: Mapped[dict | None] = mapped_column(JSON)
    spec: Mapped[dict | None] = mapped_column(JSON)
    tts_voice: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioNamedComposition(Base):
    """An immutable script cut over a project's retained videos and its timed transcript snapshot."""

    __tablename__ = "studio_named_compositions"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_studio_named_composition_name"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("studio_projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    duration_ms: Mapped[int] = mapped_column(Integer)
    graph: Mapped[dict] = mapped_column(JSON)
    transcript: Mapped[dict | None] = mapped_column(JSON)


class StudioProjectFolder(Base):
    """Persistent identity of a project folder. Positive subtree count makes it visible."""

    __tablename__ = "studio_project_folders"
    __table_args__ = (
        UniqueConstraint("tenant_id", "path", name="uq_studio_project_folders_tenant_path"),
        CheckConstraint(
            "direct_project_count >= 0 AND subtree_project_count >= direct_project_count", name="valid_project_counts"
        ),
        Index(
            "ix_studio_project_folders_active_children",
            "tenant_id",
            "parent_path",
            "path",
            postgresql_where=text("subtree_project_count > 0"),
            sqlite_where=text("subtree_project_count > 0"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(String(200))
    parent_path: Mapped[str] = mapped_column(String(200))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    direct_project_count: Mapped[int] = mapped_column(BigInteger)
    subtree_project_count: Mapped[int] = mapped_column(BigInteger)


class StudioPartnerHandoff(Base):
    """The token itself is only sent to the partner. Consumption commits with the recipient's import."""

    __tablename__ = "studio_partner_handoffs"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    partner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    sealed_source: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class StudioProjectSource(Base):
    """A named original. Pending membership becomes permanent when its owning job publishes the project."""

    __tablename__ = "studio_project_sources"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_studio_project_sources_name"),)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_projects.id", ondelete="CASCADE"), primary_key=True
    )
    upload_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploads.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    pending_job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))


class StudioEdit(Base):
    """One change to a project's cut. `actor` is who made it: api, agent or auto (filler and silence removal)."""

    __tablename__ = "studio_edits"
    __table_args__ = (UniqueConstraint("project_id", "seq", name="uq_studio_edits_project_seq"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("studio_projects.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(200))
    actor: Mapped[str] = mapped_column(String(16), default="api", server_default="api")
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL", name="fk_studio_edits_agent_run"), index=True
    )
    undone_by_agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL", name="fk_studio_edits_undo_run"), index=True
    )
    agent_undo_before: Mapped[dict | None] = mapped_column(JSON)
    ops: Mapped[list] = mapped_column(JSON)
    edl_before: Mapped[dict | None] = mapped_column(JSON)
    edl_after: Mapped[dict] = mapped_column(JSON)
    diff: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioEditingWorkflow(Base):
    """A project's recorded-video editing brief and versioned stage artifacts."""

    __tablename__ = "studio_editing_workflows"
    __table_args__ = (UniqueConstraint("project_id", name="uq_studio_editing_workflow_project"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("studio_projects.id", ondelete="CASCADE"))
    brief: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    stages: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class StudioEditingPreview(Base):
    """A server-generated preview, bound to a stage artifact and its tenant."""

    __tablename__ = "studio_editing_previews"
    __table_args__ = (
        UniqueConstraint("workflow_id", "stage_hash", "name", name="uq_studio_editing_preview_stage_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("studio_editing_workflows.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    stage_hash: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(24))
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StudioUsage(Base):
    """What a tenant used, one row per charge, for future billing: minutes of media processed, images generated,
    renders made. `quantity` is in `unit`. Rows are never edited."""

    __tablename__ = "studio_usage"
    __table_args__ = (Index("ix_studio_usage_tenant", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(24))
    quantity: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(16))
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("studio_projects.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------- commissioning (UPS-691, video_studio/commissioning/): pre-production concept approval ----------


class CommissioningEvidenceSnapshot(Base):
    """One immutable batch of evidence a run was built from. Synthetic fixtures carry freshness 'synthetic'."""

    __tablename__ = "commissioning_evidence_snapshots"
    __table_args__ = (Index("ix_comm_snapshots_tenant_channel", "tenant_id", "channel_profile_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("channel_profiles.id", ondelete="CASCADE"))
    source_kind: Mapped[str] = mapped_column(String(32))
    fixture_id: Mapped[str | None] = mapped_column(String(64))
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    freshness_status: Mapped[str] = mapped_column(String(16))
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissioningEvidenceItem(Base):
    __tablename__ = "commissioning_evidence_items"
    __table_args__ = (UniqueConstraint("snapshot_id", "external_key", name="uq_comm_evidence_snapshot_key"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commissioning_evidence_snapshots.id", ondelete="CASCADE")
    )
    external_key: Mapped[str] = mapped_column(String(64))
    topic_key: Mapped[str] = mapped_column(String(64))
    classification: Mapped[str] = mapped_column(String(24))
    kind: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(500))
    summary: Mapped[str] = mapped_column(Text)
    metric: Mapped[dict] = mapped_column(JSON)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissioningRun(Base):
    __tablename__ = "commissioning_runs"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("channel_profiles.id", ondelete="RESTRICT"))
    profile_version: Mapped[int] = mapped_column(Integer)
    profile_content_hash: Mapped[str] = mapped_column(String(64))
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("commissioning_evidence_snapshots.id", ondelete="RESTRICT")
    )
    requested_count: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    produced_count: Mapped[int] = mapped_column(Integer)
    shortfall: Mapped[dict | None] = mapped_column(JSON)
    planner_mode: Mapped[str] = mapped_column(String(24), default="deterministic")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Commission(Base):
    """One candidate video the commissioning run proposes. Its status mirrors the current revision."""

    __tablename__ = "commissions"
    __table_args__ = (
        UniqueConstraint("run_id", "topic_key", name="uq_commissions_run_topic"),
        Index("ix_commissions_tenant_status", "tenant_id", "status", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissioning_runs.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("channel_profiles.id", ondelete="RESTRICT"))
    profile_version: Mapped[int] = mapped_column(Integer)
    topic_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    current_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissionRevision(Base):
    """Immutable once written, except its status. A revision is hashed over its whole payload."""

    __tablename__ = "commission_revisions"
    __table_args__ = (UniqueConstraint("commission_id", "revision", name="uq_commission_revisions_num"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    commission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissions.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict] = mapped_column(JSON)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissionDecision(Base):
    """A reviewer's decision on one revision. At most one per revision: a repeat must match it exactly."""

    __tablename__ = "commission_decisions"
    __table_args__ = (
        # A deferred revision can take a later decision, so one row per decision kind, not one per revision.
        UniqueConstraint("commission_id", "revision", "decision", name="uq_commission_decisions_rev"),
        Index("ix_commission_decisions_lookup", "tenant_id", "commission_id", "revision"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    commission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissions.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(120))
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    changes: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissionBrief(Base):
    """The production brief an approval materializes. publication_authorized is always false."""

    __tablename__ = "commission_briefs"
    __table_args__ = (UniqueConstraint("commission_id", "revision", name="uq_commission_briefs_rev"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    commission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissions.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    revision_hash: Mapped[str] = mapped_column(String(64))
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commission_decisions.id", ondelete="RESTRICT"))
    payload: Mapped[dict] = mapped_column(JSON)
    brief_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissionReceipt(Base):
    __tablename__ = "commission_receipts"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    commission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissions.id", ondelete="CASCADE"))
    brief_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commission_briefs.id", ondelete="RESTRICT"))
    brief_hash: Mapped[str] = mapped_column(String(64))
    producer: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommissionHandoffAttempt(Base):
    """One Idempotency-Key use for a dispatch. Replays read the attempt; a key is never reused for another request."""

    __tablename__ = "commission_handoff_attempts"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_comm_handoff_tenant_idem"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    commission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commissions.id", ondelete="CASCADE"))
    brief_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("commission_briefs.id", ondelete="RESTRICT"))
    brief_hash: Mapped[str] = mapped_column(String(64))
    producer: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    receipt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commission_receipts.id", ondelete="SET NULL", name="fk_commission_handoff_attempts_receipt_id")
    )
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Film(Base):
    """Tenant-scoped DB film manifest referencing canonical Timeline, ChannelProfileVersion, Commissions, and Jobs.

    Replaces the prior JSON file store: editorial plan and reference-frame approvals are recorded as
    Commission / CommissionDecision rows, and rendered artifacts stay in their producing Job directories.
    """

    __tablename__ = "films"
    __table_args__ = (Index("ix_films_tenant_updated", "tenant_id", "updated_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    channel_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL", name="fk_films_channel_profile_id")
    )
    profile_version: Mapped[int | None] = mapped_column(Integer)
    commission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commissions.id", ondelete="SET NULL", name="fk_films_commission_id")
    )
    shot_commission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commissions.id", ondelete="SET NULL", name="fk_films_shot_commission_id")
    )
    idea: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(String(200))
    style_id: Mapped[str] = mapped_column(String(64), default="flat_design")
    style_bible: Mapped[dict] = mapped_column(JSON, default=dict)
    timeline: Mapped[dict | None] = mapped_column(JSON)
    scene_plan: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="planning")
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    latest_plan_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_plan_job_id")
    )
    latest_render_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_render_job_id")
    )
    latest_export_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_export_job_id")
    )
    latest_thumbnails_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_thumbnails_job_id")
    )
    latest_titles_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_titles_job_id")
    )
    artifacts: Mapped[dict] = mapped_column(JSON, default=dict)
    titles: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ServeAsset(Base):
    """Durable hosted asset registered for a render output or ingest transform rendition."""

    __tablename__ = "serve_assets"
    __table_args__ = (
        Index("ix_serve_assets_tenant_created", "tenant_id", "created_at"),
        Index("ix_serve_assets_tenant_job", "tenant_id", "job_id"),
        Index("ix_serve_assets_expires_at", "expires_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_serve_assets_job_id")
    )
    upload_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploads.id", ondelete="SET NULL", name="fk_serve_assets_upload_id")
    )
    kind: Mapped[str] = mapped_column(String(32))  # render, cfr_proxy, audio, thumbnail, contact_sheet, artifact
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(100))
    storage_backend: Mapped[str] = mapped_column(String(16), default="local", server_default="local")
    storage_key: Mapped[str] = mapped_column(String(1024))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    fps: Mapped[float | None] = mapped_column(Float)
    video_codec: Mapped[str | None] = mapped_column(String(32))
    audio_codec: Mapped[str | None] = mapped_column(String(32))
    cdn_url: Mapped[str | None] = mapped_column(String(2048))
    retention_ttl_s: Mapped[int | None] = mapped_column(Integer)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TenantDestination(Base):
    """Tenant-owned external delivery destination with credentials sealed by tenant_secrets."""

    __tablename__ = "tenant_destinations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_tenant_destinations_tenant_name"),
        Index("ix_tenant_destinations_tenant_created", "tenant_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(24))  # s3, r2, gcs, azure_blob, mux, vimeo, http_push
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    credentials_sealed: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DestinationDelivery(Base):
    """Durable, retryable delivery receipt for pushing a finished render to a tenant destination."""

    __tablename__ = "destination_deliveries"
    __table_args__ = (
        Index("ix_destination_deliveries_due", "status", "next_attempt_at"),
        Index("ix_destination_deliveries_tenant_job", "tenant_id", "job_id"),
        Index("ix_destination_deliveries_dest_created", "destination_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    destination_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenant_destinations.id", ondelete="CASCADE"))
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    serve_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("serve_assets.id", ondelete="SET NULL", name="fk_destination_deliveries_serve_asset_id")
    )
    source_file: Mapped[str] = mapped_column(String(200))
    remote_key: Mapped[str | None] = mapped_column(String(1024))
    remote_url: Mapped[str | None] = mapped_column(String(2048))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_status_code: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(String(300))
    receipt: Mapped[dict | None] = mapped_column(JSON)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RenderTemplate(Base):
    """Tenant-scoped parameterized RenderSpec template with typed ``{{merge}}`` variables."""

    __tablename__ = "render_templates"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_render_templates_tenant_name"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(String(500))
    spec_template: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    variables: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=list)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RenderTemplateBatch(Base):
    """Idempotent batch render record produced from a ``RenderTemplate``."""

    __tablename__ = "render_template_batches"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_rt_batches_tenant_idem"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("render_templates.id", ondelete="SET NULL"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_sha256: Mapped[str] = mapped_column(String(64))
    row_results: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VisualStylePreset(Base):
    """Tenant-owned custom visual style preset mapped to fal.ai image/video prompts (VS-08-012)."""

    __tablename__ = "visual_style_presets"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_visual_style_presets_tenant_slug"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(500), default="", server_default="")
    prompt_suffix: Mapped[str] = mapped_column(String(500))
    negative_prompt: Mapped[str | None] = mapped_column(String(500))
    default_quality_tier: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MotionScene(Base):
    """Tenant-scoped saved motion-graphics scene definition and latest render receipt (VS-10-009)."""

    __tablename__ = "motion_scenes"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_motion_scenes_tenant_name"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(String(500))
    template: Mapped[str] = mapped_column(String(48))
    spec: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    last_render_meta: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PostAnalyticsLink(Base):
    """Links a tenant's published post to an experiment variant (explicitly or after sync) and records sync status."""

    __tablename__ = "post_analytics_links"
    __table_args__ = (Index("ix_post_analytics_links_tenant_exp", "tenant_id", "experiment_id"),)
    publication_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("publications.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("experiments.id", ondelete="SET NULL"), index=True
    )
    variant_key: Mapped[str | None] = mapped_column(String(1))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PostMetricSnapshot(Base):
    """Idempotent daily post metrics pulled from YouTube, TikTok, or Instagram (VS-09-002)."""

    __tablename__ = "post_metric_snapshots"
    __table_args__ = (
        UniqueConstraint("tenant_id", "publication_id", "metric_date", name="uq_post_metric_snapshots_tenant_pub_day"),
        Index("ix_post_metric_snapshots_tenant_date", "tenant_id", "metric_date"),
        Index("ix_post_metric_snapshots_tenant_exp", "tenant_id", "experiment_id", "variant_key"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    publication_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("publications.id", ondelete="CASCADE"), index=True)
    experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("experiments.id", ondelete="SET NULL"), index=True
    )
    variant_key: Mapped[str | None] = mapped_column(String(1))
    platform: Mapped[str] = mapped_column(String(32))
    external_post_id: Mapped[str] = mapped_column(String(128))
    metric_date: Mapped[date] = mapped_column(Date)
    views: Mapped[int] = mapped_column(Integer)
    watch_seconds: Mapped[float] = mapped_column(Float)
    likes: Mapped[int] = mapped_column(Integer)
    comments: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    shares: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    impressions: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16), default="auto_sync", server_default="auto_sync")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResearchSource(Base):
    """Tenant-owned fetched web page or RSS/Atom feed entry with canonical SHA-256 checksum (VS-12-005)."""

    __tablename__ = "research_sources"
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_id", name="uq_research_sources_tenant_source_id"),
        Index("ix_research_sources_tenant_created", "tenant_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL"), index=True
    )
    source_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(24))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MusicVideo(Base):
    """Beat-synced and ASR lyric-captioned music video project (VS-10-010)."""

    __tablename__ = "music_videos"
    __table_args__ = (Index("ix_music_videos_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(500))
    audio_source_kind: Mapped[str] = mapped_column(String(24), default="media_library", server_default="media_library")
    audio_media_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    licensed_track_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    audio_provenance: Mapped[dict] = mapped_column(JSON, default=dict)
    beat_analysis: Mapped[dict] = mapped_column(JSON, default=dict)
    beat_cuts: Mapped[list] = mapped_column(JSON, default=list)
    lyrics: Mapped[dict] = mapped_column(JSON, default=dict)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    render_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_music_videos_job_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomAvatar(Base):
    """Tenant-private custom talking avatar presenter with recorded consent attestation (VS-10-004)."""

    __tablename__ = "custom_avatars"
    __table_args__ = (Index("ix_custom_avatars_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(500), default="", server_default="")
    image_path: Mapped[str] = mapped_column(String(500))
    image_sha256: Mapped[str] = mapped_column(String(64))
    license_attestation: Mapped[str] = mapped_column(String(500))
    consent_attestation: Mapped[dict] = mapped_column(JSON)
    voice_id: Mapped[str | None] = mapped_column(String(80))
    voice_consent_attestation: Mapped[str | None] = mapped_column(String(500))
    style_preset: Mapped[str] = mapped_column(String(32), default="studio_neutral", server_default="studio_neutral")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AvatarScene(Base):
    """Talking AI avatar presenter scene rendered by a commercial-licensed lip-sync provider (VS-10-004)."""

    __tablename__ = "avatar_scenes"
    __table_args__ = (Index("ix_avatar_scenes_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    avatar_id: Mapped[str] = mapped_column(String(80))
    avatar_kind: Mapped[str] = mapped_column(String(16), default="stock", server_default="stock")
    scene_type: Mapped[str] = mapped_column(String(16), default="avatar", server_default="avatar")
    title: Mapped[str] = mapped_column(String(200))
    script: Mapped[str] = mapped_column(Text)
    voice: Mapped[str] = mapped_column(String(80), default="af_bella", server_default="af_bella")
    voice_consent_attestation: Mapped[str | None] = mapped_column(String(500))
    speed: Mapped[float] = mapped_column(Float, default=1.0, server_default="1.0")
    lipsync_provider: Mapped[str] = mapped_column(String(32), default="native_lipsync", server_default="native_lipsync")
    lipsync_license: Mapped[str] = mapped_column(String(120), default="Apache-2.0", server_default="Apache-2.0")
    width: Mapped[int] = mapped_column(Integer, default=1080, server_default="1080")
    height: Mapped[int] = mapped_column(Integer, default=1920, server_default="1920")
    fps: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    background_color: Mapped[str] = mapped_column(String(16), default="#111827", server_default="#111827")
    caption_style: Mapped[str] = mapped_column(String(32), default="clean", server_default="clean")
    watermark_text: Mapped[str] = mapped_column(
        String(80), default="AI-GENERATED PRESENTER", server_default="AI-GENERATED PRESENTER"
    )
    status: Mapped[str] = mapped_column(String(24), default="draft", server_default="draft")
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_avatar_scenes_job_id")
    )
    output_path: Mapped[str | None] = mapped_column(String(500))
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    disclosure: Mapped[dict] = mapped_column(JSON, default=dict)
    provenance: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AvatarProviderConnection(Base):
    """Tenant-supplied credentials and approval for a commercial external lip-sync provider (VS-10-004)."""

    __tablename__ = "avatar_provider_connections"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", name="uq_avatar_provider_conn_tenant_provider"),
        Index("ix_avatar_provider_conn_tenant", "tenant_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(32))
    base_url: Mapped[str] = mapped_column(String(500))
    api_key_sealed: Mapped[str | None] = mapped_column(Text)
    license_name: Mapped[str] = mapped_column(String(120))
    approved_for_live_calls: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    cost_per_minute_usd: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CustomVoice(Base):
    """A tenant-private cloned or designed voice (VS-10-006).

    Cloned voices require a recorded account-holder consent attestation and a commercial-license model.
    Designed voices are synthetic voices generated from a text description under a commercial license.
    Deleted voices are removed from both the DB and disk storage.
    """

    __tablename__ = "custom_voices"
    __table_args__ = (Index("ix_custom_voices_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # "cloned" | "designed"
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    language: Mapped[str] = mapped_column(String(16), default="en-us", server_default="en-us")
    model_id: Mapped[str] = mapped_column(String(64))
    model_license: Mapped[str] = mapped_column(String(64))
    commercial_use_permitted: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    voicebox_profile_id: Mapped[str | None] = mapped_column(String(64))
    sample_upload_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    sample_sha256: Mapped[str | None] = mapped_column(String(64))
    sample_duration_ms: Mapped[int | None] = mapped_column(Integer)
    consent_recording_upload_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    consent_recording_sha256: Mapped[str | None] = mapped_column(String(64))
    consent_phrase_id: Mapped[str | None] = mapped_column(String(64))
    consent_attestation: Mapped[dict | None] = mapped_column(JSON)
    consent_attestation_sha256: Mapped[str | None] = mapped_column(String(64))
    design_spec: Mapped[dict | None] = mapped_column(JSON)
    watermark_id: Mapped[str] = mapped_column(String(64))
    preview_object_key: Mapped[str | None] = mapped_column(String(512))
    provenance: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VoiceChangeRun(Base):
    """A tenant-private voice changer conversion run on an uploaded audio or video file (VS-10-006 / F-47)."""

    __tablename__ = "voice_change_runs"
    __table_args__ = (Index("ix_voice_change_runs_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    source_upload_id: Mapped[uuid.UUID] = mapped_column()
    target_voice_id: Mapped[str] = mapped_column(String(80))
    model_id: Mapped[str] = mapped_column(String(64))
    model_license: Mapped[str] = mapped_column(String(64))
    source_kind: Mapped[str] = mapped_column(String(16))  # "audio" | "video"
    output_format: Mapped[str] = mapped_column(String(16))  # "wav" | "mp4"
    output_object_key: Mapped[str] = mapped_column(String(512))
    output_sha256: Mapped[str] = mapped_column(String(64))
    duration_ms: Mapped[int] = mapped_column(Integer)
    watermark_id: Mapped[str] = mapped_column(String(64))
    consent_attestation: Mapped[dict] = mapped_column(JSON)
    provenance: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SelfAvatar(Base):
    """Account holder's own custom avatar enrolled from recorded video + recorded consent statement (VS-10-005)."""

    __tablename__ = "self_avatars"
    __table_args__ = (Index("ix_self_avatars_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(500), default="", server_default="")
    account_holder_name: Mapped[str] = mapped_column(String(120))
    source_video_path: Mapped[str] = mapped_column(String(500))
    source_video_sha256: Mapped[str] = mapped_column(String(64))
    source_video_duration_ms: Mapped[int] = mapped_column(Integer)
    source_video_width: Mapped[int] = mapped_column(Integer)
    source_video_height: Mapped[int] = mapped_column(Integer)
    portrait_path: Mapped[str] = mapped_column(String(500))
    portrait_sha256: Mapped[str] = mapped_column(String(64))
    consent_recording_path: Mapped[str] = mapped_column(String(500))
    consent_recording_sha256: Mapped[str] = mapped_column(String(64))
    consent_recording_duration_ms: Mapped[int] = mapped_column(Integer)
    consent_method: Mapped[str] = mapped_column(String(32))
    consent_attestation: Mapped[dict] = mapped_column(JSON)
    default_voice: Mapped[str] = mapped_column(String(80), default="af_bella", server_default="af_bella")
    voice_consent_attestation: Mapped[str | None] = mapped_column(String(500))
    style_preset: Mapped[str] = mapped_column(String(32), default="studio_clean", server_default="studio_clean")
    watermark_text: Mapped[str] = mapped_column(
        String(80), default="AI-GENERATED SELF-AVATAR", server_default="AI-GENERATED SELF-AVATAR"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SelfAvatarRender(Base):
    """One rendered talking-head MP4 generated from a tenant's custom self-avatar (VS-10-005)."""

    __tablename__ = "self_avatar_renders"
    __table_args__ = (
        Index("ix_self_avatar_renders_tenant_created", "tenant_id", "created_at"),
        Index("ix_self_avatar_renders_avatar_created", "avatar_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    avatar_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("self_avatars.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    script: Mapped[str] = mapped_column(Text)
    voice: Mapped[str] = mapped_column(String(80), default="af_bella", server_default="af_bella")
    voice_consent_attestation: Mapped[str | None] = mapped_column(String(500))
    speed: Mapped[float] = mapped_column(Float, default=1.0, server_default="1.0")
    lipsync_provider: Mapped[str] = mapped_column(
        String(32), default="native_self_lipsync", server_default="native_self_lipsync"
    )
    lipsync_license: Mapped[str] = mapped_column(String(120), default="Apache-2.0", server_default="Apache-2.0")
    width: Mapped[int] = mapped_column(Integer, default=1080, server_default="1080")
    height: Mapped[int] = mapped_column(Integer, default=1920, server_default="1920")
    fps: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    background_color: Mapped[str] = mapped_column(String(16), default="#111827", server_default="#111827")
    caption_style: Mapped[str] = mapped_column(String(32), default="clean", server_default="clean")
    watermark_text: Mapped[str] = mapped_column(
        String(80), default="AI-GENERATED SELF-AVATAR", server_default="AI-GENERATED SELF-AVATAR"
    )
    status: Mapped[str] = mapped_column(String(24), default="succeeded", server_default="succeeded")
    output_path: Mapped[str | None] = mapped_column(String(500))
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    disclosure: Mapped[dict] = mapped_column(JSON)
    provenance: Mapped[dict] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class MusicTrack(Base):
    """Tenant-scoped commercial-licensed AI music track (VS-10-007)."""

    __tablename__ = "music_tracks"
    __table_args__ = (
        Index("ix_music_tracks_tenant_created", "tenant_id", "created_at"),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_music_tracks_tenant_idem"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    prompt: Mapped[str] = mapped_column(Text)
    model_id: Mapped[str] = mapped_column(String(120))
    provider: Mapped[str] = mapped_column(String(32))
    upstream_model: Mapped[str] = mapped_column(String(200))
    mood: Mapped[str] = mapped_column(String(32), default="upbeat", server_default="upbeat")
    genre: Mapped[str] = mapped_column(String(32), default="electronic", server_default="electronic")
    bpm: Mapped[int] = mapped_column(Integer)
    seed: Mapped[int] = mapped_column(BigInteger)
    instrumental: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    duration_ms: Mapped[int] = mapped_column(Integer)
    sample_rate: Mapped[int] = mapped_column(Integer)
    channels: Mapped[int] = mapped_column(Integer)
    audio_codec: Mapped[str] = mapped_column(String(32))
    content_type: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(512))
    commercial_use_permitted: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    license_id: Mapped[str] = mapped_column(String(120))
    license_summary: Mapped[str] = mapped_column(Text)
    provenance: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    media_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LinkImport(Base):
    """Owner-attested YouTube or social video link import with stored provenance (VS-09-007)."""

    __tablename__ = "link_imports"
    __table_args__ = (
        CheckConstraint("rights_attested = true", name="rights_attested_true"),
        CheckConstraint(
            "license_basis IN ('owner', 'authorized-license', 'public-domain', 'creative-commons')",
            name="valid_license_basis",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name="valid_status",
        ),
        Index("ix_link_imports_tenant_created", "tenant_id", "created_at"),
        Index("ix_link_imports_tenant_upload", "tenant_id", "upload_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    upload_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("uploads.id", ondelete="SET NULL"), index=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_projects.id", ondelete="SET NULL"), index=True
    )
    platform: Mapped[str] = mapped_column(String(32))
    source_url: Mapped[str] = mapped_column(Text)
    external_video_id: Mapped[str | None] = mapped_column(String(128))
    source_title: Mapped[str | None] = mapped_column(String(300))
    source_author: Mapped[str | None] = mapped_column(String(200))
    filename: Mapped[str | None] = mapped_column(String(200))
    downloader: Mapped[str] = mapped_column(String(32), default="http", server_default="http")
    rights_attested: Mapped[bool] = mapped_column(Boolean)
    rights_statement: Mapped[str] = mapped_column(Text)
    license_basis: Mapped[str] = mapped_column(String(32), default="owner", server_default="owner")
    attested_by: Mapped[str] = mapped_column(String(160))
    attested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attribution: Mapped[str | None] = mapped_column(String(200))
    provenance: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StoryboardRecord(Base):
    """Tenant-scoped Storyboard / Production Timeline planning document with approval gate."""

    __tablename__ = "storyboards"
    __table_args__ = (Index("ix_storyboards_tenant_updated", "tenant_id", "updated_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    schema_version: Mapped[str] = mapped_column(String(16), default="1", server_default="1")
    status: Mapped[str] = mapped_column(String(32), default="awaiting_approval", server_default="awaiting_approval")
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    content_hash: Mapped[str] = mapped_column(String(64))
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    compiled_render_spec: Mapped[dict | None] = mapped_column(JSON)
    approved_content_hash: Mapped[str | None] = mapped_column(String(64))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(200))
    approval_notes: Mapped[str | None] = mapped_column(Text)
    commission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("commissions.id", ondelete="SET NULL", name="fk_storyboards_commission_id")
    )
    latest_render_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_storyboards_render_job_id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StyleFromUrlJob(Base):
    """Tenant-owned Style-from-URL analysis job, resumable stage state, report, and custom template draft."""

    __tablename__ = "style_from_url_jobs"
    __table_args__ = (
        Index("ix_style_from_url_jobs_tenant_created", "tenant_id", "created_at"),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name="valid_status",
        ),
        CheckConstraint(
            "completeness IN ('full', 'partial')",
            name="valid_completeness",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    source_url: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(String(32), default="direct", server_default="direct")
    requested_name: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="queued", server_default="queued")
    completeness: Mapped[str] = mapped_column(String(16), default="full", server_default="full")
    current_stage: Mapped[str | None] = mapped_column(String(32))
    progress: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    fallback_reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    stage_states: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=dict)
    events: Mapped[list] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), default=list)
    measured_profile: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    style_report: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    template_draft: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    storyboard_skeleton: Mapped[list | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    field_citations: Mapped[list | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    preview_meta: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    saved_template_id: Mapped[str | None] = mapped_column(String(96))
    paid_model_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    media_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChannelStudio(Base):
    """Faceless channel factory Channel Brain extending ChannelProfile with style frame, voice, and 5-beat template."""

    __tablename__ = "channel_studios"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slug", name="uq_channel_studios_tenant_slug"),
        Index("ix_channel_studios_tenant_created", "tenant_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL", name="fk_channel_studios_profile_id"),
        nullable=True,
    )
    slug: Mapped[str] = mapped_column(String(48))
    name: Mapped[str] = mapped_column(String(200))
    niche: Mapped[str] = mapped_column(String(200))
    audience: Mapped[str] = mapped_column(String(500), default="", server_default="")
    tone: Mapped[str] = mapped_column(String(200), default="", server_default="")
    language: Mapped[str] = mapped_column(String(16), default="en", server_default="en")
    look_prompt: Mapped[str] = mapped_column(Text, default="", server_default="")
    style_frame_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    style_frame_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    style_frame_features: Mapped[dict] = mapped_column(JSON, default=dict)
    style_bible: Mapped[dict] = mapped_column(JSON, default=dict)
    character_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    narrator_voice: Mapped[str] = mapped_column(String(120), default="af_heart", server_default="af_heart")
    narrator_voice_style: Mapped[str] = mapped_column(String(64), default="playful", server_default="playful")
    narrator_speed: Mapped[float] = mapped_column(Float, default=1.0, server_default="1.0")
    script_template: Mapped[list] = mapped_column(JSON, default=list)
    episode_length_s: Mapped[int] = mapped_column(Integer, default=45, server_default="45")
    aspect: Mapped[str] = mapped_column(String(16), default="vertical", server_default="vertical")
    cadence: Mapped[dict] = mapped_column(JSON, default=dict)
    packaging_rules: Mapped[dict] = mapped_column(JSON, default=dict)
    drift_threshold: Mapped[float] = mapped_column(Float, default=0.72, server_default="0.72")
    max_scene_retries: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    max_usd_per_episode: Mapped[float] = mapped_column(Float, default=1.5, server_default="1.5")
    art_profile_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    art_profile_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    art_banner_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    art_banner_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChannelStudioBatch(Base):
    """Batch of N Channel Studio episodes created from one topic list, all inheriting the channel brain."""

    __tablename__ = "channel_studio_batches"
    __table_args__ = (Index("ix_channel_studio_batches_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_studios.id", ondelete="CASCADE", name="fk_cs_batches_channel_id")
    )
    name: Mapped[str] = mapped_column(String(200))
    topics: Mapped[list] = mapped_column(JSON, default=list)
    episode_ids: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="completed", server_default="completed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChannelStudioEpisode(Base):
    """One episode produced through a Channel Studio brain with style-drift QA, self-review, and approval gate."""

    __tablename__ = "channel_studio_episodes"
    __table_args__ = (
        Index("ix_channel_studio_episodes_tenant_created", "tenant_id", "created_at"),
        Index("ix_channel_studio_episodes_channel_created", "channel_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    channel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channel_studios.id", ondelete="CASCADE", name="fk_cs_episodes_channel_id")
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_studio_batches.id", ondelete="SET NULL", name="fk_cs_episodes_batch_id"),
        nullable=True,
    )
    episode_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    topic: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(32), default="awaiting_approval", server_default="awaiting_approval")
    approval_status: Mapped[str] = mapped_column(String(32), default="pending", server_default="pending")
    publish_authorized: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    approval_notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    brain_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    task_list: Mapped[list] = mapped_column(JSON, default=list)
    script: Mapped[dict] = mapped_column(JSON, default=dict)
    scenes: Mapped[list] = mapped_column(JSON, default=list)
    qa_report: Mapped[dict] = mapped_column(JSON, default=dict)
    self_review: Mapped[dict] = mapped_column(JSON, default=dict)
    budget_ledger: Mapped[dict] = mapped_column(JSON, default=dict)
    packaging: Mapped[dict] = mapped_column(JSON, default=dict)
    render_verify: Mapped[dict] = mapped_column(JSON, default=dict)
    output_mp4_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL", name="fk_cs_episodes_job_id"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ColabComputeJob(Base):
    """Owner/internal-only Google Colab GPU compute job with license verification, session hygiene, and unit logging."""

    __tablename__ = "colab_compute_jobs"
    __table_args__ = (Index("ix_colab_compute_jobs_tenant_created", "tenant_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    model_id: Mapped[str] = mapped_column(String(120))
    model_license: Mapped[str] = mapped_column(String(120))
    gpu_tier: Mapped[str] = mapped_column(String(16), default="L4", server_default="L4")
    session_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="succeeded", server_default="succeeded")
    runtime_disconnected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    hygiene_status: Mapped[str] = mapped_column(String(32), default="pending", server_default="pending")
    duration_s: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    compute_units_used: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    estimated_usd_equivalent: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    request_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BillingWebhookEvent(Base):
    """Provider-neutral billing webhook event ids already handled (idempotent replay guard)."""

    __tablename__ = "billing_webhook_events"
    provider: Mapped[str] = mapped_column(String(24), primary_key=True)
    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), default="", server_default="")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PolarSubscription(Base):
    """Per-tenant Polar subscription ordering and terminal-cancellation state."""

    __tablename__ = "polar_subscriptions"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    last_event_at: Mapped[int] = mapped_column(BigInteger)
    terminal: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class BillingCreditLedger(Base):
    """Idempotent per-tenant credit top-up and refund clawback ledger (VS-10-002).

    Each Polar order grants AI credits (1 credit = $0.01 = 10,000 micros) and bonus render
    seconds (roll-over 12 months). Deduplicated atomically on `(provider, external_order_id, entry_type)`.
    """

    __tablename__ = "billing_credit_ledger"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "external_order_id",
            "entry_type",
            name="uq_billing_credit_ledger_provider_order_type",
        ),
        Index("ix_billing_credit_ledger_tenant_created", "tenant_id", "created_at"),
        Index("ix_billing_credit_ledger_tenant_expires", "tenant_id", "expires_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(24), default="polar", server_default="polar")
    external_order_id: Mapped[str] = mapped_column(String(255))
    entry_type: Mapped[str] = mapped_column(String(24), default="topup_grant", server_default="topup_grant")
    pack_id: Mapped[str] = mapped_column(String(32))
    product_id: Mapped[str | None] = mapped_column(String(255))
    credits_delta: Mapped[int] = mapped_column(Integer)
    ai_allowance_micros: Mapped[int] = mapped_column(BigInteger)
    bonus_render_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    webhook_event_id: Mapped[str | None] = mapped_column(Text)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResearchedScriptRun(Base):
    """Tenant-scoped researched script run with fact sheet, verification, citations, and rubric (VS-15-004)."""

    __tablename__ = "researched_script_runs"
    __table_args__ = (
        Index("ix_researched_script_runs_tenant_created", "tenant_id", "created_at"),
        Index("ix_researched_script_runs_tenant_status", "tenant_id", "status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    topic: Mapped[str] = mapped_column(String(500))
    domain: Mapped[str] = mapped_column(String(24), default="general")
    status: Mapped[str] = mapped_column(String(24))  # "passed" | "failed"
    title: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)
    outline: Mapped[dict | None] = mapped_column(JSON)
    fact_sheet: Mapped[dict] = mapped_column(JSON)
    script: Mapped[dict | None] = mapped_column(JSON)
    verification: Mapped[dict] = mapped_column(JSON)
    rubric_score: Mapped[float | None] = mapped_column(Float)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class YouTubeVideoAnalytics(Base):
    """Idempotent job-linked YouTube Analytics v2 snapshots per (tenant, video, period) (VS-12-007)."""

    __tablename__ = "youtube_video_analytics"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "external_video_id",
            "period_start",
            "period_end",
            name="uq_yt_video_analytics_tenant_video_period",
        ),
        CheckConstraint("video_format IN ('short', 'long_form')", name="video_format_valid"),
        CheckConstraint("period_start <= period_end", name="period_order"),
        CheckConstraint("views >= 0", name="views_nonneg"),
        CheckConstraint("watch_time_minutes >= 0", name="watch_time_nonneg"),
        CheckConstraint("avg_view_duration_seconds >= 0", name="avg_view_duration_nonneg"),
        CheckConstraint("subscribers_gained >= 0", name="subscribers_gained_nonneg"),
        CheckConstraint("subscribers_lost >= 0", name="subscribers_lost_nonneg"),
        CheckConstraint("impressions IS NULL OR impressions >= 0", name="impressions_nonneg"),
        CheckConstraint(
            "impressions_ctr IS NULL OR "
            "(video_format = 'long_form' AND impressions > 0 AND impressions_ctr >= 0.0 AND impressions_ctr <= 100.0)",
            name="no_fake_ctr",
        ),
        Index("ix_yt_video_analytics_tenant_job", "tenant_id", "job_id"),
        Index("ix_yt_video_analytics_tenant_format", "tenant_id", "video_format"),
        Index("ix_yt_video_analytics_tenant_pub", "tenant_id", "publication_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    external_video_id: Mapped[str] = mapped_column(String(128))
    publication_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("publications.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    channel_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL"), index=True
    )
    video_format: Mapped[str] = mapped_column(String(16))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    views: Mapped[int] = mapped_column(Integer)
    watch_time_minutes: Mapped[float] = mapped_column(Float)
    avg_view_duration_seconds: Mapped[float] = mapped_column(Float)
    avg_view_percentage: Mapped[float | None] = mapped_column(Float)
    subscribers_gained: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    subscribers_lost: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    likes: Mapped[int | None] = mapped_column(Integer)
    comments: Mapped[int | None] = mapped_column(Integer)
    shares: Mapped[int | None] = mapped_column(Integer)
    impressions: Mapped[int | None] = mapped_column(Integer)
    impressions_ctr: Mapped[float | None] = mapped_column(Float)
    retention_curve: Mapped[list | None] = mapped_column(JSON)
    schema_version: Mapped[str] = mapped_column(String(64))
    metric_definitions: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RetentionFormatSpecRow(Base):
    """Per-format retention window configuration owned by a tenant (VS-15-011; never a hardcoded constant)."""

    __tablename__ = "retention_format_specs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "format_key", name="uq_retention_format_specs_tenant_key"),
        CheckConstraint("hook_window_s > 0", name="hook_window_positive"),
        CheckConstraint(
            "opening_segment_window_s IS NULL OR opening_segment_window_s >= hook_window_s",
            name="opening_window_ge_hook",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    format_key: Mapped[str] = mapped_column(String(64))
    hook_window_s: Mapped[float] = mapped_column(Float)
    opening_segment_window_s: Mapped[float | None] = mapped_column(Float)
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    spec_metadata: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RetentionTimelineSnapshotRow(Base):
    """Published-video retention curve deterministically mapped to timeline events (VS-15-011)."""

    __tablename__ = "retention_timeline_snapshots"
    __table_args__ = (
        CheckConstraint("retention_status IN ('available', 'unavailable')", name="retention_status_valid"),
        CheckConstraint("video_duration_ms > 0", name="video_duration_positive"),
        CheckConstraint("configured_hook_window_s > 0", name="configured_hook_positive"),
        CheckConstraint("effective_hook_window_s > 0", name="effective_hook_positive"),
        CheckConstraint("opening_segment_window_s > 0", name="opening_segment_positive"),
        CheckConstraint("point_count >= 0", name="point_count_nonneg"),
        CheckConstraint(
            "(retention_status = 'unavailable' AND point_count = 0 AND "
            "hook_retention_ratio IS NULL AND opening_segment_retention_ratio IS NULL) OR "
            "(retention_status = 'available' AND point_count > 0)",
            name="unavailable_never_zero",
        ),
        Index("ix_ret_tl_snap_tenant_job", "tenant_id", "job_id"),
        Index("ix_ret_tl_snap_tenant_pub", "tenant_id", "publication_id"),
        Index("ix_ret_tl_snap_tenant_fmt", "tenant_id", "format_key"),
        Index("ix_ret_tl_snap_tenant_yt_fmt", "tenant_id", "youtube_analytics_record_id", "format_key"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    external_video_id: Mapped[str] = mapped_column(String(128))
    publication_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("publications.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    youtube_analytics_record_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("youtube_video_analytics.id", ondelete="SET NULL"), index=True
    )
    format_key: Mapped[str] = mapped_column(String(64))
    configured_hook_window_s: Mapped[float] = mapped_column(Float)
    effective_hook_window_s: Mapped[float] = mapped_column(Float)
    opening_segment_window_s: Mapped[float] = mapped_column(Float)
    video_duration_ms: Mapped[int] = mapped_column(Integer)
    retention_status: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(64))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    point_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    hook_retention_ratio: Mapped[float | None] = mapped_column(Float)
    opening_segment_retention_ratio: Mapped[float | None] = mapped_column(Float)
    format_spec: Mapped[dict] = mapped_column(JSON)
    timeline_events: Mapped[list] = mapped_column(JSON)
    mapped_points: Mapped[list] = mapped_column(JSON)
    hook_summary: Mapped[dict | None] = mapped_column(JSON)
    opening_segment_summary: Mapped[dict | None] = mapped_column(JSON)
    event_summaries: Mapped[list] = mapped_column(JSON)
    schema_version: Mapped[str] = mapped_column(String(64))
    metric_definitions: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RetentionTimelinePointRow(Base):
    """One authorized retention point stored with its time, mapped timeline event, retrieval time, and definition."""

    __tablename__ = "retention_timeline_points"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "point_index", name="uq_ret_tl_points_snap_idx"),
        CheckConstraint("point_index >= 0", name="point_index_nonneg"),
        CheckConstraint("time_ms >= 0", name="time_ms_nonneg"),
        CheckConstraint("time_s >= 0", name="time_s_nonneg"),
        CheckConstraint("elapsed_ratio >= 0.0 AND elapsed_ratio <= 1.0", name="elapsed_ratio_range"),
        CheckConstraint("audience_watch_ratio >= 0.0", name="watch_ratio_nonneg"),
        CheckConstraint(
            "relative_retention_performance IS NULL OR "
            "(relative_retention_performance >= 0.0 AND relative_retention_performance <= 1.0)",
            name="rel_perf_range",
        ),
        CheckConstraint(
            "timeline_event_kind IS NULL OR timeline_event_kind IN ('scene', 'shot')",
            name="event_kind_valid",
        ),
        Index("ix_ret_tl_points_tenant_snap", "tenant_id", "snapshot_id"),
        Index("ix_ret_tl_points_snap_event", "snapshot_id", "timeline_event_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("retention_timeline_snapshots.id", ondelete="CASCADE"), index=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    point_index: Mapped[int] = mapped_column(Integer)
    time_ms: Mapped[int] = mapped_column(Integer)
    time_s: Mapped[float] = mapped_column(Float)
    elapsed_ratio: Mapped[float] = mapped_column(Float)
    audience_watch_ratio: Mapped[float] = mapped_column(Float)
    relative_retention_performance: Mapped[float | None] = mapped_column(Float)
    timeline_event_id: Mapped[str | None] = mapped_column(String(128))
    timeline_event_kind: Mapped[str | None] = mapped_column(String(16))
    in_hook_window: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    in_opening_segment: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    metric_definition: Mapped[dict] = mapped_column(JSON)


DIRECTOR_RUN_STATUSES = frozenset(
    {"queued", "running", "awaiting_approval", "approved", "rejected", "failed", "cancelled"}
)


class DirectorRun(Base):
    """Agentic Director production run with open task loop, pixel critiques, cost log, and approval gate."""

    __tablename__ = "director_runs"
    __table_args__ = (
        Index("ix_director_runs_tenant_created", "tenant_id", "created_at"),
        Index("ix_director_runs_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    brief: Mapped[str] = mapped_column(Text)
    format: Mapped[str] = mapped_column(String(16), default="16:9", server_default="16:9")
    target_duration_s: Mapped[int] = mapped_column(Integer, default=300, server_default="300")
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("channel_profiles.id", ondelete="SET NULL"), nullable=True
    )
    style_profile: Mapped[dict] = mapped_column(JSON, default=dict)
    benchmark_profile: Mapped[dict] = mapped_column(JSON, default=dict)
    model: Mapped[str] = mapped_column(String(160), default="anthropic/claude-opus-5.5")
    budget_usd: Mapped[float] = mapped_column(Float, default=10.0, server_default="10.0")
    spent_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    status: Mapped[str] = mapped_column(String(32), default="queued", server_default="queued")
    stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    task_list: Mapped[list] = mapped_column(JSON, default=list)
    style_frame: Mapped[dict] = mapped_column(JSON, default=dict)
    production_log: Mapped[dict] = mapped_column(JSON, default=dict)
    output_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    artifact_manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    approval_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DirectorRunEvent(Base):
    """Append-only live event stream for an Agentic Director run (supports cursor polling and SSE)."""

    __tablename__ = "director_run_events"
    __table_args__ = (Index("ix_director_run_events_run_id", "run_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("director_runs.id", ondelete="CASCADE"))
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    engine = create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
    )

    @event.listens_for(engine, "connect")
    def _utc_session(connection, _record) -> None:
        # Timestamps come back in the session's zone, so a server not set to UTC would change what the API returns.
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
        connection.commit()

    return engine


@lru_cache
def _sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    session = _sessionmaker()()
    try:
        yield session
        if session.is_active:
            session.commit()
        else:
            session.rollback()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    with session_scope() as s:
        yield s


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_tenant(db: Session, name: str, plan: str = "free", *, billing_status: str = "active") -> tuple[Tenant, str]:
    """Create a tenant with one API key. The raw key is returned once and never stored."""
    from video_studio.quotas import PLANS

    if plan not in PLANS:
        raise ValueError(f"unknown plan {plan!r}; choose one of {', '.join(PLANS)}")
    if billing_status not in BILLING_STATUSES:
        raise ValueError(f"unknown billing_status {billing_status!r}")
    tenant = Tenant(name=name, plan=plan, billing_status=billing_status)
    db.add(tenant)
    db.flush()
    _, raw = create_api_key(db, tenant.id)
    return tenant, raw


def create_api_key(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    role: str = "owner",
    user_id: uuid.UUID | None = None,
) -> tuple[ApiKey, str]:
    """Add one API key to a tenant. The raw key is returned once; only its SHA-256 is stored."""
    if role not in TEAM_ROLES:
        raise ValueError(f"unknown role {role!r}; choose one of {', '.join(TEAM_ROLES)}")
    raw = API_KEY_PREFIX + secrets.token_urlsafe(32)
    key = ApiKey(tenant_id=tenant_id, user_id=user_id, role=role, key_hash=hash_key(raw))
    db.add(key)
    db.flush()
    return key, raw
