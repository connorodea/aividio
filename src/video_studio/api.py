import json
import logging
import mimetypes
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import __version__, api_errors, openapi_doc
from video_studio.backpressure import InflightLimitMiddleware
from video_studio.caption_pipeline import CaptionOptions
from video_studio.config import get_settings
from video_studio.db import (
    TERMINAL,
    ApiKey,
    Batch,
    Job,
    JobStatus,
    Tenant,
    get_session,
    hash_key,
    session_scope,
    utcnow,
)
from video_studio.edits import EditRequest
from video_studio.estimate import JobEstimateOut, estimate_job_plan
from video_studio.observability import RequestContextMiddleware, audit, bind, configure_logging, render_prometheus
from video_studio.source_inputs import (
    ArticleUrlSource,
    AudioUploadSource,
    PdfUploadSource,
    SocialPostSource,
    SourceInput,
    SourceInputSpec,
    SourceInputValidationError,
    extract_social_post_source,
    source_default_topic,
    validate_article_url,
)
from video_studio.storage import (
    DOWNLOADABLE,
    SigningError,
    available_downloads,
    check_writable,
    job_dir,
    sign,
    verify,
)
from video_studio.telemetry import init_telemetry
from video_studio.voices import VOICE_ID_PATTERN

log = logging.getLogger(__name__)
BILLING_REFUSED = "the billing provider could not complete this request; retry later"
configure_logging(get_settings().log_level)
app = FastAPI(title="Video Studio API", version=__version__)
api_errors.install(app)
openapi_doc.install(app)
init_telemetry("api", get_settings())
# Added first, so it runs inside the request context and refused requests still count in the metrics.
app.add_middleware(InflightLimitMiddleware, limit=get_settings().api_max_inflight, exempt=("/health", "/v1/media/"))
app.add_middleware(RequestContextMiddleware)

DbSession = Annotated[Session, Depends(get_session, scope="function")]


_LIMITER = None


def _limiter():
    global _LIMITER
    if _LIMITER is None:
        from video_studio.ratelimit import MemoryRateLimiter, RedisRateLimiter

        backend = get_settings().rate_limit_backend
        if backend == "redis":
            import redis

            _LIMITER = RedisRateLimiter(redis.Redis.from_url(get_settings().redis_url, socket_timeout=0.5))
        elif backend == "memory":
            _LIMITER = MemoryRateLimiter()
        else:
            _LIMITER = False
    return _LIMITER


# `/v1/auth` and `/v1/billing` stay reachable so unpaid users can sign in, check status, and pay.
# `/v1/media/` stays exempt intentionally: signed download URLs are short-lived tokens for already-completed renders,
# and unpaid tenants cannot mint new download links because `/v1/jobs/{id}/files` is gated by 402.
_ENTITLEMENT_EXEMPT_PREFIXES = ("/v1/auth", "/v1/billing", "/v1/media/")
_ENTITLEMENT_EXEMPT_EXACT = frozenset({"/health", "/ready", "/llms.txt", "/metrics"})


def _entitlement_exempt(path: str) -> bool:
    if path in _ENTITLEMENT_EXEMPT_EXACT:
        return True
    if path == "/v1/media/resolve" or path == "/v1/media/items" or path.startswith("/v1/media/items/"):
        return False
    for prefix in _ENTITLEMENT_EXEMPT_PREFIXES:
        if path == prefix or path.startswith(prefix if prefix.endswith("/") else f"{prefix}/"):
            return True
    return False


_VIEWER_MUTATION_EXEMPT_PREFIXES = ("/v1/auth/sessions", "/v1/auth/logout")
_VIEWER_MUTATION_EXEMPT_EXACT = frozenset({"/v1/graphql"})


def _viewer_allowed_mutation(path: str) -> bool:
    if path in _VIEWER_MUTATION_EXEMPT_EXACT:
        return True
    return any(path == p or path.startswith(f"{p}/") for p in _VIEWER_MUTATION_EXEMPT_PREFIXES)


def _require_owner_role(request: Request) -> None:
    if getattr(request.state, "role", "owner") != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "owner role required for this action")


def current_tenant(
    request: Request, db: DbSession, authorization: Annotated[str | None, Header(include_in_schema=False)] = None
) -> uuid.UUID:
    from video_studio.auth import (
        SESSION_COOKIE_NAME,
        lookup_active_session,
        resolve_session_role,
        verify_cookie_csrf,
    )

    tenant_id: uuid.UUID
    rl_subject: str
    role: str = "owner"

    if authorization and authorization.startswith("Bearer "):
        key = db.execute(
            select(ApiKey).where(ApiKey.key_hash == hash_key(authorization[7:].strip()), ApiKey.revoked_at.is_(None))
        ).scalar_one_or_none()
        if key is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API key", headers={"WWW-Authenticate": "Bearer"})
        request.state.api_key_id = key.id  # GET /v1/keys marks it "current"; revoking it needs confirm_self
        if key.user_id is not None:
            request.state.user_id = key.user_id
        role = key.role or "owner"
        request.state.role = role
        tenant_id = key.tenant_id
        rl_subject = str(key.id)
    elif raw_session := request.cookies.get(SESSION_COOKIE_NAME):
        verify_cookie_csrf(request, get_settings())
        sess = lookup_active_session(db, raw_session)
        if sess is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired session")
        resolved_role = resolve_session_role(db, sess)
        if resolved_role is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired session")
        request.state.session_id = sess.id
        request.state.user_id = sess.user_id
        request.state.role = resolved_role
        role = resolved_role
        tenant_id = sess.tenant_id
        rl_subject = f"sess:{sess.id}"
    else:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "missing bearer token", headers={"WWW-Authenticate": "Bearer"}
        )

    bind(tenant_id=str(tenant_id))
    limiter = _limiter()
    if limiter:
        from video_studio.ratelimit import LIMITS, tier_for

        kind = tier_for(request.method, request.url.path)
        verdict = limiter.hit(f"{rl_subject}:{kind}", LIMITS[kind])
        if not verdict.allowed:
            audit("rate_limited", kind=kind)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "rate limit exceeded",
                headers={
                    "Retry-After": str(max(1, verdict.retry_after_s)),
                    "X-RateLimit-Remaining": str(verdict.remaining),
                    "X-RateLimit-Consumed": str(LIMITS[kind].capacity - verdict.remaining),
                },
            )

    if role == "viewer" and request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
        if not _viewer_allowed_mutation(request.url.path):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "viewer role is read-only")

    if not _entitlement_exempt(request.url.path):
        tenant = db.get(Tenant, tenant_id)
        if tenant is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
        if tenant.billing_status != "active":
            pricing_url = f"{get_settings().web_origin}/pricing"
            raise HTTPException(
                status.HTTP_402_PAYMENT_REQUIRED,
                {
                    "code": "payment_required",
                    "message": f"an active subscription is required (status: {tenant.billing_status})",
                    "billing_status": tenant.billing_status,
                    "pricing_url": pricing_url,
                    "upgrade_url": pricing_url,
                },
            )
    return tenant_id


TenantId = Annotated[uuid.UUID, Depends(current_tenant)]


# ---------- API keys (PR-02): list, create and revoke this tenant's keys; rotation is create then revoke ----------

# A leaked key can mint more keys, so cap how many can be live at once; revoking frees a slot.
MAX_ACTIVE_KEYS = 20


class ApiKeyOut(BaseModel):
    """Never carries the raw key or its hash: the id is how a key is named."""

    id: uuid.UUID
    created_at: datetime
    revoked_at: datetime | None
    active: bool
    current: bool = Field(description="true for the key that authenticated this request")


class ApiKeyCreated(ApiKeyOut):
    api_key: str = Field(description="the raw key; shown only in this response")


def _key_out(key: ApiKey, request: Request) -> ApiKeyOut:
    return ApiKeyOut(
        id=key.id,
        created_at=key.created_at,
        revoked_at=key.revoked_at,
        active=key.revoked_at is None,
        current=key.id == getattr(request.state, "api_key_id", None),
    )


def _active_keys(db: Session, tenant_id: uuid.UUID) -> int:
    return len(db.execute(select(ApiKey.id).where(ApiKey.tenant_id == tenant_id, ApiKey.revoked_at.is_(None))).all())


def _lock_tenant(db: Session, tenant_id: uuid.UUID, request: Request | None = None) -> None:
    """Serialize key changes per tenant, refresh ORM state, and verify the caller's key was not just revoked."""
    db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
    db.expire_all()
    caller_id = getattr(request.state, "api_key_id", None) if request is not None else None
    if caller_id is not None:
        still_active = db.execute(
            select(ApiKey.id).where(ApiKey.id == caller_id, ApiKey.tenant_id == tenant_id, ApiKey.revoked_at.is_(None))
        ).scalar_one_or_none()
        if still_active is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API key", headers={"WWW-Authenticate": "Bearer"})


@app.get("/v1/keys", response_model=list[ApiKeyOut])
def list_keys(tenant_id: TenantId, request: Request, db: DbSession) -> list[ApiKeyOut]:
    keys = db.execute(
        select(ApiKey).where(ApiKey.tenant_id == tenant_id).order_by(ApiKey.created_at, ApiKey.id)
    ).scalars()
    return [_key_out(k, request) for k in keys]


@app.post("/v1/keys", status_code=status.HTTP_201_CREATED, response_model=ApiKeyCreated)
def create_key(tenant_id: TenantId, request: Request, db: DbSession) -> ApiKeyCreated:
    from video_studio.db import create_api_key

    _require_owner_role(request)
    _lock_tenant(db, tenant_id, request)
    if _active_keys(db, tenant_id) >= MAX_ACTIVE_KEYS:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{MAX_ACTIVE_KEYS} active keys already; revoke one before creating another"
        )
    key, raw = create_api_key(db, tenant_id)
    db.commit()
    audit("api_key.created", credential_id=str(key.id))
    return ApiKeyCreated(**_key_out(key, request).model_dump(), api_key=raw)


@app.post("/v1/keys/{key_id}/revoke", response_model=ApiKeyOut)
def revoke_key(
    tenant_id: TenantId,
    key_id: uuid.UUID,
    request: Request,
    db: DbSession,
    confirm_self: Annotated[bool, Query(description="required to revoke the key this request uses")] = False,
) -> ApiKeyOut:
    _require_owner_role(request)
    _lock_tenant(db, tenant_id, request)
    key = db.execute(
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if key is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    if key.revoked_at is not None:
        return _key_out(key, request)
    is_self = key.id == getattr(request.state, "api_key_id", None)
    if is_self and not confirm_self:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "this is the key this request uses; pass ?confirm_self=true to revoke it",
        )
    if _active_keys(db, tenant_id) <= 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "cannot revoke the tenant's last active key; create another key first"
        )
    key.revoked_at = utcnow()
    db.commit()
    audit("api_key.revoked", credential_id=str(key.id), self_revoke=is_self)
    return _key_out(key, request)


@app.post("/v1/keys/{key_id}/rotate", status_code=status.HTTP_201_CREATED, response_model=ApiKeyCreated)
def rotate_key(tenant_id: TenantId, key_id: uuid.UUID, request: Request, db: DbSession) -> ApiKeyCreated:
    from video_studio.db import create_api_key

    _require_owner_role(request)
    _lock_tenant(db, tenant_id, request)
    key = db.execute(
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if key is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    if key.revoked_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "API key is already revoked")
    if _active_keys(db, tenant_id) > MAX_ACTIVE_KEYS:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"more than {MAX_ACTIVE_KEYS} active keys already; revoke extras before rotating"
        )
    is_self = key.id == getattr(request.state, "api_key_id", None)
    key.revoked_at = utcnow()
    new_key, raw = create_api_key(db, tenant_id)
    db.commit()
    audit("api_key.created", credential_id=str(new_key.id), rotated_from=str(key.id))
    audit("api_key.revoked", credential_id=str(key.id), self_revoke=is_self, replaced_by=str(new_key.id))
    return ApiKeyCreated(**_key_out(new_key, request).model_dump(), api_key=raw)


# Resolved at creation time to the tenant's recommended template (GET /v1/recommendations).
AUTO_TEMPLATE = "auto"

# A voice id from GET /v1/voices: a Kokoro voice ("bf_emma"), a Fish Audio reference ("fish:<ref>"),
# a profile on the tenant's own Voicebox ("voicebox:<profile id>"), or a tenant-private cloned/designed voice
# ("custom:<uuid>"). Whether it exists is checked per request (see _check_voice).
VoiceId = Annotated[
    str | None,
    Field(
        min_length=4,
        max_length=80,
        pattern=VOICE_ID_PATTERN,
    ),
]
# Kokoro speed: 1.0 is the voice's natural pace. None keeps the template's pace.
Speed = Annotated[float | None, Field(ge=0.7, le=1.3, allow_inf_nan=False)]
# Paid AI images/clips or free stock (GET /v1/visuals). None = the server default: "ai" when it has an AI provider.
Visuals = Annotated[
    Literal["ai", "stock"] | None, Field(description="ai (paid AI images) or stock (free); see GET /v1/visuals")
]
# Per-job visual style preset (built-in slug or tenant custom style id/slug; GET /v1/visual-styles).
VisualStyleRef = Annotated[
    str | None,
    Field(
        min_length=2,
        max_length=64,
        description="visual style preset slug or custom style id (e.g. anime, watercolor, claymation, cinematic)",
    ),
]
# Per-job fal.ai quality tier (GET /v1/visual-styles).
QualityTier = Annotated[
    Literal["standard", "high", "ultra"] | None,
    Field(description="fal.ai model quality tier: standard, high, or ultra (see GET /v1/visual-styles)"),
]


class LowerThirdSpec(BaseModel):
    """A timed brand-kit lower-third nameplate overlay placed on the generated video."""

    text: str = Field(min_length=1, max_length=120)
    subtitle: str = Field(default="", max_length=160)
    start_ms: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=3000, ge=200, le=30000)


class JobCreate(BaseModel):
    topic: str | None = Field(default=None, min_length=3, max_length=500)
    template: str = "bold"
    # Caption an uploaded video instead of generating one from a topic (see POST /v1/uploads).
    source_upload_id: uuid.UUID | None = None
    captions: CaptionOptions | None = None
    # Narrate this script instead of writing one (docs/integrations/MONEYPRINTERTURBO.md); the topic is its title.
    script: str | None = Field(default=None, max_length=5000)
    # Scene transitions (GET /v1/transitions), effects pack toggle, and music bed override; topic jobs only.
    transition: str = "auto"
    effects: bool = True
    music: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    # Narrator for a topic job (GET /v1/voices) and its speed.
    voice: VoiceId = None
    speed: Speed = None
    visuals: Visuals = None
    visual_style: VisualStyleRef = Field(
        default=None,
        validation_alias=AliasChoices("visual_style", "style"),
        description="visual style preset slug or custom style id (alias: style); see GET /v1/visual-styles",
    )
    quality_tier: QualityTier = Field(
        default=None,
        validation_alias=AliasChoices("quality_tier", "model_tier"),
        description="fal.ai model quality tier: standard | high | ultra (alias: model_tier); see GET /v1/visual-styles",
    )
    # Narrate with this audio upload (POST /v1/uploads, kind "audio") instead of text-to-speech.
    voiceover_upload_id: uuid.UUID | None = None
    # Multimodal source input (VS-08-011): article URL, PDF upload, social post text, or audio upload.
    source: SourceInput | None = None
    # Generated videos only (uploads use captions.style). None keeps the template's own captions; burned-in
    # captions are always on.
    caption_style: str | None = Field(default=None, description="a caption style id from GET /v1/caption-styles")
    caption_font: uuid.UUID | None = Field(default=None, description="a font id from GET /v1/caption-fonts")
    caption_emoji: bool | None = Field(default=None, description="icons on key words; None keeps the style's own")
    # Make the video for this channel profile (POST /v1/channels): its voice, speed, caption style and template
    # fill in whatever this request leaves out, and the job records the profile version (docs/CHANNELS.md).
    channel_id: uuid.UUID | None = None
    # Saved settings (POST /v1/presets) or full tenant brand kits (POST /v1/brand-kits) that fill whatever this
    # request leaves out; precedence: request, preset, brand kit, channel. The job copies/snapshots which ones it used.
    preset_id: uuid.UUID | None = None
    brand_kit_id: uuid.UUID | None = None
    brand_kit: uuid.UUID | Literal["default"] | None = None
    # Trained consistent character (POST /v1/characters + /train) reused across jobs.
    character_id: uuid.UUID | None = None
    # Called once when the job finishes (docs/API.md "Webhooks"); needs POST /v1/webhooks/secret first.
    webhook_url: str | None = Field(default=None, max_length=2048)
    # Opt-in webhook event types for this job ("job.terminal", "job.stage"). None inherits key/tenant config.
    webhook_events: list[Literal["job.terminal", "job.stage"]] | None = Field(default=None, min_length=1, max_length=2)
    # Reusable tenant media library assets (POST /v1/media): scene visuals, corner logo watermark, and music bed.
    scene_media_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=40)
    music_media_id: uuid.UUID | None = None
    logo_media_id: uuid.UUID | None = None
    logo_corner: Literal["top-left", "top-right", "bottom-left", "bottom-right"] = "top-right"
    music_gain_db: float | None = Field(default=None, ge=-48.0, le=0.0, allow_inf_nan=False)
    music_duck: bool | None = None
    # Researched script mode (VS-15-004): "researched" forces fact-sheet + citation checks on non-medical topics.
    research_mode: Literal["auto", "researched"] | None = None
    # Timed lower-third nameplate overlays rendered when a brand kit is applied to the job.
    lower_thirds: list[LowerThirdSpec] = Field(default_factory=list, max_length=20)

    @field_validator("webhook_url")
    @classmethod
    def _webhook_url_shape(cls, v: str | None) -> str | None:
        from video_studio.webhooks import url_shape_problem

        problem = url_shape_problem(v) if v is not None else None
        if problem:
            raise ValueError(problem)
        return v

    @field_validator("webhook_events")
    @classmethod
    def _dedupe_webhook_events(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return list(dict.fromkeys(v))

    @field_validator("caption_style")
    @classmethod
    def _known_caption_style(cls, v: str | None) -> str | None:
        from video_studio.caption_styles import STYLES, is_known_style

        if v is not None and not is_known_style(v):
            raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
        return v

    def caption_options(self) -> dict:
        """The caption keys stored in Job.options; empty when every caption option is left at its default."""
        opts = {
            "caption_style": self.caption_style,
            "caption_font": str(self.caption_font) if self.caption_font else None,
            "caption_emoji": self.caption_emoji,
        }
        return {k: v for k, v in opts.items() if v is not None}

    @model_validator(mode="after")
    def _one_source(self) -> "JobCreate":
        if self.source_upload_id is None and self.topic is None and self.source is None:
            raise ValueError("give a topic, a source, or a source_upload_id to caption an uploaded video")
        if self.source is not None:
            if self.source_upload_id is not None:
                raise ValueError("source cannot be combined with source_upload_id")
            if self.script is not None:
                raise ValueError("source generates its own script; leave out script")
            if self.voiceover_upload_id is not None:
                raise ValueError("source cannot be combined with voiceover_upload_id")
            if self.source.kind == "audio" and (self.voice is not None or self.speed is not None):
                raise ValueError("voice and speed do not apply to an audio source job")
        if self.source_upload_id is None and self.captions is not None:
            raise ValueError("captions options apply only to a job with a source_upload_id")
        if self.source_upload_id is not None and self.script is not None:
            raise ValueError("script applies only to a job made from a topic")
        if self.source_upload_id is not None and (self.voice is not None or self.speed is not None):
            raise ValueError("voice and speed apply only to a job made from a topic")
        if self.source_upload_id is not None and (
            self.transition != "auto" or not self.effects or self.music is not None
        ):
            raise ValueError("transition, effects and music apply only to a job made from a topic")
        from video_studio.templates import PACK_TRANSITIONS

        if self.transition in PACK_TRANSITIONS and not self.effects:
            raise ValueError("this transition comes from the effects pack; it needs effects on")
        if self.source_upload_id is not None and self.visuals is not None:
            raise ValueError("visuals apply only to a job made from a topic")
        if self.research_mode is not None and (
            self.source_upload_id is not None
            or self.script is not None
            or self.voiceover_upload_id is not None
            or self.source is not None
        ):
            raise ValueError("research_mode applies only to a topic job without script, source, or voiceover")
        if self.source_upload_id is not None and (self.visual_style is not None or self.quality_tier is not None):
            raise ValueError("visual_style and quality_tier apply only to a job made from a topic")
        if self.lower_thirds and (self.source_upload_id is not None or self.source is not None):
            raise ValueError("lower_thirds applies only to a topic, script, or voiceover job with a brand kit")
        if self.source_upload_id is not None and self.caption_options():
            raise ValueError("caption_style, caption_font and caption_emoji apply to generated videos; use captions")
        saved = self.channel_id or self.preset_id or self.brand_kit_id or self.brand_kit
        if self.caption_emoji is not None and self.caption_style is None and saved is None:
            raise ValueError("caption_emoji needs a caption_style")
        if self.brand_kit_id is not None and self.brand_kit is not None and self.brand_kit != self.brand_kit_id:
            raise ValueError("pass either brand_kit_id or brand_kit, not both")
        if self.source_upload_id is not None and self.channel_id is not None:
            raise ValueError("channel_id applies only to a job made from a topic")
        if self.source_upload_id is not None and (
            self.preset_id is not None or self.brand_kit_id is not None or self.brand_kit is not None
        ):
            raise ValueError("preset_id and brand_kit_id apply only to a job made from a topic")
        if self.source_upload_id is not None and self.character_id is not None:
            raise ValueError("character_id applies only to a job made from a topic")
        if self.voiceover_upload_id is not None:
            if self.source_upload_id is not None:
                raise ValueError("voiceover_upload_id applies only to a job made from a topic")
            if self.script is not None:
                raise ValueError("a voiceover job's script and captions come from its audio; leave out script")
            if self.voice is not None or self.speed is not None:
                raise ValueError("voice and speed do not apply to a job narrated by a voiceover")
        if self.webhook_events is not None and self.webhook_url is None:
            raise ValueError("webhook_events requires webhook_url")
        has_library_media = bool(self.scene_media_ids or self.music_media_id or self.logo_media_id)
        if self.source_upload_id is not None and has_library_media:
            raise ValueError("scene_media_ids, music_media_id and logo_media_id apply only to a job made from a topic")
        if (self.music_gain_db is not None or self.music_duck is not None) and self.music_media_id is None:
            raise ValueError("music_gain_db and music_duck require music_media_id")
        if self.logo_corner != "top-right" and self.logo_media_id is None:
            raise ValueError("logo_corner requires logo_media_id")
        return self

    def library_media_options(self) -> dict:
        """The job's stored tenant media library options: only what the caller set."""
        opts: dict = {}
        if self.scene_media_ids:
            opts["scene_media_ids"] = [str(m) for m in self.scene_media_ids]
        if self.music_media_id is not None:
            opts["music_media_id"] = str(self.music_media_id)
            if self.music_gain_db is not None:
                opts["music_gain_db"] = self.music_gain_db
            if self.music_duck is not None:
                opts["music_duck"] = self.music_duck
        if self.logo_media_id is not None:
            opts["logo_media_id"] = str(self.logo_media_id)
            opts["logo_corner"] = self.logo_corner
        return opts

    def look(self):
        from video_studio.templates import Look

        return Look(transition=self.transition, effects=self.effects, music=self.music)

    def narration_options(self) -> dict:
        """The job's stored options for a topic job: only what the caller set."""
        voiceover = str(self.voiceover_upload_id) if self.voiceover_upload_id else None
        opts = {
            "script": self.script,
            "voice": self.voice,
            "speed": self.speed,
            "voiceover_upload_id": voiceover,
            "visuals": self.visuals,
            "visual_style": self.visual_style,
            "quality_tier": self.quality_tier,
            "research_mode": self.research_mode,
        }
        return {k: v for k, v in opts.items() if v is not None}

    def source_options(self) -> dict:
        """Serialized multimodal source spec when `source` is provided."""
        if self.source is None:
            return {}
        return {"source": self.source.model_dump(mode="json", exclude_none=True)}

    def look_options(self) -> dict:
        """The job's stored look: only what differs from the defaults, so existing jobs keep the same options."""
        opts: dict = {}
        if self.transition != "auto":
            opts["transition"] = self.transition
        if not self.effects:
            opts["effects"] = False
        if self.music is not None:
            opts["music"] = self.music
        return opts

    @field_validator("music")
    @classmethod
    def _valid_music(cls, v: str | None) -> str | None:
        if v is not None and ".." in v:
            raise ValueError("music must be 'none' or a safe lowercase track identifier")
        return v

    @field_validator("transition")
    @classmethod
    def _known_transition(cls, v: str) -> str:
        from video_studio.templates import TRANSITIONS

        if v not in TRANSITIONS:
            raise ValueError(f"unknown transition; choose one of {', '.join(TRANSITIONS)}")
        return v

    @field_validator("script")
    @classmethod
    def _valid_script(cls, v: str | None) -> str | None:
        if v is None:
            return None
        from video_studio.script_text import validate_script

        validate_script(v)
        return v.strip()

    @field_validator("template")
    @classmethod
    def _known_template(cls, v: str) -> str:
        import re

        from video_studio.templates import TEMPLATES

        if v == AUTO_TEMPLATE or v in TEMPLATES:
            return v
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", v) or len(v) > 96:
            raise ValueError(f"unknown template; choose one of {', '.join(TEMPLATES)} or {AUTO_TEMPLATE}")
        return v

    @field_validator("topic")
    @classmethod
    def _clean(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        if len(v) < 3:
            raise ValueError("topic must have at least 3 visible characters")
        return v


class JobOut(BaseModel):
    id: uuid.UUID
    topic: str
    template: str
    kind: str = "video"
    source_job_id: uuid.UUID | None = None
    source_upload_id: uuid.UUID | None = None
    options: dict | None = None
    status: JobStatus
    stage: str | None
    progress: float
    detail: str | None
    attempts: int
    error: str | None
    result: dict | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    purged_at: datetime | None = None
    quarantined: bool = False
    quarantine: dict | None = None

    @field_validator("options", mode="after")
    @classmethod
    def _strip_internal_options(cls, v: dict | None) -> dict | None:
        if v is None:
            return None
        public = {k: item for k, item in v.items() if not k.startswith("_")}
        return public or None


def _out(job: Job) -> JobOut:
    from video_studio.jobs import is_quarantined, quarantine_info

    out = JobOut.model_validate(job, from_attributes=True)
    out.quarantined = is_quarantined(job)
    out.quarantine = quarantine_info(job)
    if job.kind == "studio_import":
        from video_studio.studio.import_source import public_text

        # Pre-encryption native imports stored the original URL in their options and sometimes their diagnostics.
        if out.options:
            out.options.pop("url", None)
            for key in ("name", "filename", "folder"):
                value = out.options.get(key)
                if isinstance(value, str) and public_text(value, "") != value:
                    out.options.pop(key)
        out.topic = public_text(out.topic, "Media import")
        out.error = public_text(out.error, "The media import failed.")
        out.detail = public_text(out.detail, "Importing media")
    return out


def _owned_job(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    job = db.execute(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


@app.get("/health")
async def health() -> dict:
    """Liveness: the process is up. Use /ready for dependency checks. Async, so it needs no worker thread."""
    return {"status": "ok", "version": __version__}


@app.get("/llms.txt", response_class=PlainTextResponse)
def llms_txt() -> PlainTextResponse:
    """Public, like /health: it describes the API and holds nothing about a tenant."""
    from video_studio.llms import render

    return PlainTextResponse(render(get_settings().public_base_url))


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness: database and Redis reachable, data directory writable, production config valid. 503 when any fails."""
    from sqlalchemy import text

    from video_studio.db import get_engine

    checks: dict[str, str] = {}
    try:
        with get_engine().connect() as conn:
            conn.execute(text("select 1"))
        checks["database"] = "ok"
    except Exception as exc:
        log.warning("readiness: database down (%s)", type(exc).__name__)
        checks["database"] = "down"
    try:
        import redis

        redis.Redis.from_url(get_settings().redis_url, socket_timeout=1).ping()
        checks["redis"] = "ok"
    except Exception as exc:
        log.warning("readiness: redis down (%s)", type(exc).__name__)
        checks["redis"] = "down"
    try:
        check_writable(get_settings().data_dir)
        checks["storage"] = "ok"
    except OSError as exc:
        log.warning("readiness: storage down (%s)", type(exc).__name__)
        checks["storage"] = "down"
    # The same rules that refuse to start a production process; a running process whose settings changed since
    # startup shows up here instead of answering 200.
    from video_studio.config import production_problems

    problems = production_problems(get_settings())
    if problems:
        log.warning("readiness: production config invalid (%s)", ", ".join(name for name, _ in problems))
        checks["config"] = "bad"
    else:
        checks["config"] = "ok"
    ok = all(v == "ok" for v in checks.values())
    body: dict[str, object] = {"status": "ok" if ok else "degraded", **checks}
    if problems:
        body["config_problems"] = [name for name, _ in problems]
    return JSONResponse(body, status_code=200 if ok else 503)


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(db: DbSession, authorization: Annotated[str | None, Header()] = None) -> PlainTextResponse:
    """Prometheus text format. Job counts come from the database so they include every worker process."""
    import hmac

    token = get_settings().metrics_token
    if not token:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "metrics are off: set VS_METRICS_TOKEN")
    # bytes: compare_digest raises TypeError on a non-ASCII str, and a header can hold one
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "metrics token required")
    from sqlalchemy import func

    from video_studio.jobs import count_quarantined_jobs
    from video_studio.observability_metrics import refresh_observability_metrics

    refresh_observability_metrics(db, get_settings())
    counts = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    lines = ["# HELP video_studio_jobs Jobs currently in each status (all tenants).", "# TYPE video_studio_jobs gauge"]
    lines += [f'video_studio_jobs{{status="{s.value}"}} {counts.get(s, 0)}' for s in JobStatus]
    lines += [
        "# HELP video_studio_jobs_quarantined Quarantined poison-pill jobs in dead-letter state (all tenants).",
        "# TYPE video_studio_jobs_quarantined gauge",
        f"video_studio_jobs_quarantined {count_quarantined_jobs(db)}",
    ]
    return PlainTextResponse(render_prometheus() + "\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


def _require_storage() -> None:
    """Refuse new work before a job row exists: the render could not write its files anyway."""
    try:
        check_writable(get_settings().data_dir)
    except OSError as exc:
        log.error("data directory not writable: %s", type(exc).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", {"Retry-After": "30"}) from exc


def _resolve_stage_events(db: Session, tenant_id: uuid.UUID, request: Request | None, body: JobCreate) -> bool:
    """Whether this job opts into `job.stage` webhooks: per-job webhook_events > key/tenant config > off."""
    if body.webhook_url is None:
        return False
    if body.webhook_events is not None:
        return "job.stage" in body.webhook_events
    from video_studio.db import WebhookSecret

    key_id = getattr(getattr(request, "state", None), "api_key_id", None)
    key_row = db.get(ApiKey, key_id) if key_id is not None else None
    if key_row is not None and key_row.stage_webhooks:
        return True
    secret_row = db.get(WebhookSecret, tenant_id)
    return bool(secret_row is not None and secret_row.stage_events)


def create_job_with_options(
    body: JobCreate,
    tenant_id: uuid.UUID,
    db: Session,
    idempotency_key: str | None = None,
    *,
    request: Request = None,
    extra_options: dict | None = None,
) -> JobOut:
    """Create a job via `create_job`, merging internal `extra_options` into `job.options` before enqueue."""
    token = _EXTRA_JOB_OPTIONS.set(extra_options)
    try:
        return create_job(body, tenant_id, db, idempotency_key, request=request)
    finally:
        _EXTRA_JOB_OPTIONS.reset(token)


from contextvars import ContextVar  # noqa: E402

_EXTRA_JOB_OPTIONS: ContextVar[dict | None] = ContextVar("_EXTRA_JOB_OPTIONS", default=None)


@app.post("/v1/jobs", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def create_job(
    body: JobCreate,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
    *,
    request: Request = None,
) -> JobOut:
    from video_studio.worker import enqueue

    _require_storage()
    if idempotency_key:
        existing = db.execute(
            select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing:
            from video_studio.webhooks import stage_events_of, url_of

            if url_of(db, existing.id) != body.webhook_url:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different webhook_url")
            if (
                body.webhook_url is not None
                and body.webhook_events is not None
                and stage_events_of(db, existing.id) != ("job.stage" in body.webhook_events)
            ):
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with different webhook_events")
            if body.source_upload_id is not None or existing.source_upload_id is not None:
                if existing.source_upload_id != body.source_upload_id:
                    raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different upload")
                if existing.options != (body.captions or CaptionOptions()).model_dump():
                    raise HTTPException(
                        status.HTTP_409_CONFLICT, "idempotency key reused with different caption options"
                    )
                return _out(existing)
            if existing.channel_profile_id != body.channel_id:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different channel")
            used_preset = ((existing.options or {}).get("preset") or {}).get("id")
            if used_preset != (str(body.preset_id) if body.preset_id else None):
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different preset")
            existing_bk = (existing.options or {}).get("brand_kit") or {}
            used_bk = existing_bk.get("id")
            if body.brand_kit == "default":
                if existing_bk.get("requested") != "default":
                    raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different brand_kit")
            else:
                wanted_bk = body.brand_kit_id or (body.brand_kit if isinstance(body.brand_kit, uuid.UUID) else None)
                if existing_bk.get("from_channel") and wanted_bk is None:
                    pass
                elif used_bk != (str(wanted_bk) if wanted_bk else None) or existing_bk.get("requested") == "default":
                    raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different brand_kit")
            used_char = ((existing.options or {}).get("character") or {}).get("id")
            if used_char != (str(body.character_id) if body.character_id else None):
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different character_id")
            # Replay the preset/brand-kit defaults from the first request so later edits or deletes never 409/404.
            _fill_preset_defaults(body, (existing.options or {}).get("_preset_defaults") or {})
            if body.channel_id is not None:
                # Compare against the profile version the first request used, not one edited since.
                _apply_channel(db, tenant_id, body, version=(existing.options or {}).get("channel", {}).get("version"))
            wanted_source = body.source_options().get("source")
            if (existing.options or {}).get("source") != wanted_source:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different source")
            if body.topic is not None and existing.topic != body.topic:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different topic")
            if body.source is None and existing.topic != body.topic:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different topic")
            if (existing.options or {}).get("script") != body.script:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different script")
            wanted = body.narration_options()
            # Normalize a visual_style UUID or mixed-case slug against the originally stored style/snapshot.
            existing_opts = existing.options or {}
            if wanted.get("visual_style") is not None:
                snap = existing_opts.get("_visual_style_snapshot")
                req_style = str(wanted["visual_style"]).strip()
                if isinstance(snap, dict) and snap.get("preset_id") == req_style:
                    wanted["visual_style"] = snap.get("id")
                    if wanted.get("quality_tier") is None and snap.get("default_quality_tier") is not None:
                        wanted["quality_tier"] = snap.get("default_quality_tier")
                else:
                    wanted["visual_style"] = req_style.lower()
                    if isinstance(snap, dict) and snap.get("id") == wanted["visual_style"]:
                        if wanted.get("quality_tier") is None and snap.get("default_quality_tier") is not None:
                            wanted["quality_tier"] = snap.get("default_quality_tier")
            for option in (
                "voice",
                "speed",
                "voiceover_upload_id",
                "visuals",
                "visual_style",
                "quality_tier",
            ):
                if existing_opts.get(option) != wanted.get(option):
                    raise HTTPException(status.HTTP_409_CONFLICT, f"idempotency key reused with a different {option}")
            existing_lt = list(existing_opts.get("lower_thirds") or [])
            wanted_lt = [lt.model_dump(mode="json") for lt in body.lower_thirds]
            if existing_lt != wanted_lt:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with different lower_thirds")
            look_keys = ("transition", "effects", "music")
            if {k: (existing.options or {}).get(k) for k in look_keys} != {
                k: body.look_options().get(k) for k in look_keys
            }:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "idempotency key reused with different transition, effects or music"
                )
            stored = {k: v for k, v in (existing.options or {}).items() if k.startswith("caption_")}
            if stored != body.caption_options():
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with different caption options")
            lib_keys = (
                "scene_media_ids",
                "music_media_id",
                "music_gain_db",
                "music_duck",
                "logo_media_id",
                "logo_corner",
            )
            stored_lib = {k: (existing.options or {}).get(k) for k in lib_keys if k in (existing.options or {})}
            if stored_lib != body.library_media_options():
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "idempotency key reused with different media library assets"
                )
            # "auto" may resolve differently over time, so only an explicit template can conflict.
            if body.template != AUTO_TEMPLATE and existing.template != body.template:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different template")
            return _out(existing)
    saved_presets = _apply_presets(db, tenant_id, body)
    channel = _apply_channel(db, tenant_id, body, saved_presets=saved_presets) if body.channel_id is not None else None
    _require_lower_thirds_brand_kit(body, saved_presets)
    resolved_tpl_pair = None
    if body.source_upload_id is None:
        resolved_tpl_pair = _resolve_template_obj(db, tenant_id, body.template)
        _tpl_obj = resolved_tpl_pair[1]
        if body.lower_thirds and _tpl_obj.allows_longform:
            raise _unprocessable("lower_thirds", "lower_thirds is not supported on long-form templates")
        if _tpl_obj.allows_longform or _tpl_obj.is_landscape:
            from video_studio.longform import LongformPlanRestrictionError, validate_template_and_plan_for_longform
            from video_studio.usage import plan_for

            try:
                validate_template_and_plan_for_longform(
                    _tpl_obj,
                    plan_for(db.get(Tenant, tenant_id), get_settings()),
                    origin="tenant",
                    require_longform_template=False,
                )
            except LongformPlanRestrictionError as exc:
                raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    character_snapshot = _resolve_character(tenant_id, body) if body.character_id is not None else None
    _check_voice(db, tenant_id, body.voice)
    style_snapshot = _resolve_job_visual_style_and_tier(db, tenant_id, body)
    if body.webhook_url is not None:
        from video_studio.webhooks import target_problem

        problem = target_problem(db, tenant_id, body.webhook_url)
        if problem:
            raise _unprocessable("webhook_url", problem)
    from video_studio.usage import admit

    decision = admit(db, tenant_id, utcnow())
    if not decision.allowed:
        db.rollback()
        audit("job.rejected_quota", reason=decision.reason)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 60)},
        )
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, get_settings(), tenant_id, operation="jobs.create", rollback_on_deny=True)
    if body.visuals == "ai" or body.quality_tier in ("high", "ultra"):
        from video_studio.billing import check_ai_credit_entitlement

        check_ai_credit_entitlement(db, get_settings(), tenant_id, operation="jobs.create", rollback_on_deny=True)
    if body.source_upload_id is not None:
        job = _upload_job(db, tenant_id, body, idempotency_key)
    else:
        assert resolved_tpl_pair is not None
        template, tpl_obj = resolved_tpl_pair
        source_filename: str | None = None
        if body.source is not None:
            source_filename, _ = _check_source(db, tenant_id, body.source, lock=True)
        if body.voiceover_upload_id is not None:
            _check_voiceover(db, tenant_id, body.voiceover_upload_id, template, tail_ms=tpl_obj.tail_ms)
        if body.caption_font is not None:
            from video_studio.caption_api import owned_font

            try:
                owned_font(db, tenant_id, body.caption_font)
            except HTTPException:
                db.rollback()
                raise
        if body.scene_media_ids or body.music_media_id or body.logo_media_id:
            from video_studio.media_library_api import validate_job_library_media

            try:
                validate_job_library_media(
                    get_settings(),
                    tenant_id,
                    scene_media_ids=body.scene_media_ids,
                    music_media_id=body.music_media_id,
                    logo_media_id=body.logo_media_id,
                )
            except HTTPException:
                db.rollback()
                raise
        from video_studio.templates import TEMPLATES

        options = {
            **body.narration_options(),
            **body.source_options(),
            **body.look_options(),
            **body.caption_options(),
            **body.library_media_options(),
        }
        if style_snapshot is not None:
            options["_visual_style_snapshot"] = style_snapshot
        if channel is not None:
            options["channel"] = channel
        if character_snapshot is not None:
            options["character"] = character_snapshot
        if body.lower_thirds:
            options["lower_thirds"] = [lt.model_dump(mode="json") for lt in body.lower_thirds]
        options.update(saved_presets)
        if template not in TEMPLATES:
            options["_custom_template"] = tpl_obj.model_dump(mode="json")
        extra_opts = _EXTRA_JOB_OPTIONS.get()
        if extra_opts:
            options.update(extra_opts)
        resolved_topic = (
            body.topic if body.topic is not None else source_default_topic(body.source, upload_filename=source_filename)
        )
        job = Job(
            tenant_id=tenant_id,
            topic=resolved_topic,
            template=template,
            idempotency_key=idempotency_key,
            options=options or None,
            channel_profile_id=body.channel_id,
        )
    db.add(job)
    try:
        if body.webhook_url is not None:
            from video_studio.db import WebhookDelivery

            db.flush()
            db.add(
                WebhookDelivery(
                    job_id=job.id,
                    tenant_id=tenant_id,
                    url=body.webhook_url,
                    stage_events=_resolve_stage_events(db, tenant_id, request, body),
                )
            )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "concurrent request with the same idempotency key") from exc
    try:
        enqueue(job.id)
    except Exception as exc:
        log.exception("enqueue failed for job %s", job.id)
        job.status, job.error, job.finished_at = JobStatus.FAILED, "could not enqueue job", utcnow()
        db.commit()
        from video_studio.job_events import publish_job_event

        publish_job_event(job.id, "job.failed", status="failed", error=job.error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc
    db.refresh(job)
    if body.character_id is not None:
        from video_studio import characters as ch

        ch.record_character_job_use(ch.characters_root(get_settings().data_dir), tenant_id, body.character_id, job.id)
    audit("job.created", job_id=str(job.id))
    return _out(job)


@app.post("/v1/jobs/estimate", response_model=JobEstimateOut)
def estimate_job(body: JobCreate, tenant_id: TenantId, db: DbSession) -> JobEstimateOut:
    """Validate a job request and estimate quota, expected duration and provider cost without creating a job."""
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import is_audio, upload_kind
    from video_studio.usage import current_usage, plan_for

    saved_presets = _apply_presets(db, tenant_id, body)
    channel = _apply_channel(db, tenant_id, body, saved_presets=saved_presets) if body.channel_id is not None else None
    _require_lower_thirds_brand_kit(body, saved_presets)
    resolved_tpl_pair = None
    if body.source_upload_id is None:
        resolved_tpl_pair = _resolve_template_obj(db, tenant_id, body.template)
        _tpl_obj = resolved_tpl_pair[1]
        if body.lower_thirds and _tpl_obj.allows_longform:
            raise _unprocessable("lower_thirds", "lower_thirds is not supported on long-form templates")
        if _tpl_obj.allows_longform or _tpl_obj.is_landscape:
            from video_studio.longform import LongformPlanRestrictionError, validate_template_and_plan_for_longform
            from video_studio.usage import plan_for

            try:
                validate_template_and_plan_for_longform(
                    _tpl_obj,
                    plan_for(db.get(Tenant, tenant_id), get_settings()),
                    origin="tenant",
                    require_longform_template=False,
                )
            except LongformPlanRestrictionError as exc:
                raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if body.character_id is not None:
        _resolve_character(tenant_id, body)
    _check_voice(db, tenant_id, body.voice)
    _resolve_job_visual_style_and_tier(db, tenant_id, body)
    if body.webhook_url is not None:
        from video_studio.webhooks import target_problem

        problem = target_problem(db, tenant_id, body.webhook_url)
        if problem:
            raise _unprocessable("webhook_url", problem)

    tenant = db.get(Tenant, tenant_id)
    now = utcnow()
    plan = plan_for(tenant)
    usage = current_usage(db, tenant, now, include_reserved=True)
    upload_duration_ms: int | None = None

    if body.source_upload_id is not None:
        upload = db.execute(
            select(Upload).where(Upload.id == body.source_upload_id, Upload.tenant_id == tenant_id)
        ).scalar_one_or_none()
        if upload is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
        if upload.status != UploadStatus.READY:
            raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status.value}, not ready")
        if upload_kind(upload.filename) == "pdf":
            raise _unprocessable("source_upload_id", "this upload is a PDF; pass it in source")
        if upload_kind(upload.filename) == "image":
            raise _unprocessable("source_upload_id", "captioning requires a video upload")
        if is_audio(upload.filename):
            raise _unprocessable(
                "source_upload_id", "this upload is audio; pass it as voiceover_upload_id with a topic"
            )
        upload_duration_ms = upload.duration_ms
        template = (body.captions or CaptionOptions()).style
        resolved_topic = body.topic
        tpl_obj = None
    else:
        assert resolved_tpl_pair is not None
        template, tpl_obj = resolved_tpl_pair
        source_filename: str | None = None
        if body.source is not None:
            source_filename, upload_duration_ms = _check_source(db, tenant_id, body.source, lock=False)
        if body.voiceover_upload_id is not None:
            upload = db.execute(
                select(Upload).where(Upload.id == body.voiceover_upload_id, Upload.tenant_id == tenant_id)
            ).scalar_one_or_none()
            if upload is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "voiceover upload not found")
            if upload.status != UploadStatus.READY:
                raise HTTPException(status.HTTP_409_CONFLICT, f"voiceover upload is {upload.status.value}, not ready")
            if not is_audio(upload.filename):
                raise _unprocessable(
                    "voiceover_upload_id", "this upload is a video; a voiceover is a .wav, .mp3, .m4a or .flac upload"
                )
            upload_duration_ms = upload.duration_ms
        if body.caption_font is not None:
            from video_studio.caption_api import owned_font

            owned_font(db, tenant_id, body.caption_font)
        if body.scene_media_ids or body.music_media_id or body.logo_media_id:
            from video_studio.media_library_api import validate_job_library_media

            validate_job_library_media(
                get_settings(),
                tenant_id,
                scene_media_ids=body.scene_media_ids,
                music_media_id=body.music_media_id,
                logo_media_id=body.logo_media_id,
            )
        resolved_topic = (
            body.topic
            if body.topic is not None
            else (
                source_default_topic(body.source, upload_filename=source_filename) if body.source is not None else None
            )
        )

    return estimate_job_plan(
        topic=resolved_topic,
        template=template,
        script=body.script,
        voice=body.voice,
        speed=body.speed,
        visuals=body.visuals,
        source_upload_id=body.source_upload_id,
        voiceover_upload_id=body.voiceover_upload_id,
        captions=body.captions,
        caption_style=body.caption_style,
        settings=get_settings(),
        plan=plan,
        usage=usage,
        now=now,
        anchor_day=tenant.created_at.day,
        upload_duration_ms=upload_duration_ms,
        preset_snapshot=saved_presets.get("preset"),
        brand_kit_snapshot=saved_presets.get("brand_kit"),
        channel_snapshot=channel,
        template_obj=tpl_obj,
        visual_style=body.visual_style,
        quality_tier=body.quality_tier,
    )


def _resolve_job_visual_style_and_tier(
    db: Session,
    tenant_id: uuid.UUID,
    body: JobCreate,
) -> dict | None:
    """Resolve `visual_style` (built-in or tenant custom style) and validate `quality_tier` against the plan."""
    from video_studio import visual_styles

    style_snapshot: dict | None = None
    if body.visual_style is not None:
        try:
            spec = visual_styles.resolve_visual_style(db, tenant_id, body.visual_style)
        except visual_styles.VisualStyleNotFoundError as exc:
            db.rollback()
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except visual_styles.UnknownVisualStyleError as exc:
            db.rollback()
            raise _unprocessable("visual_style", str(exc)) from exc
        assert spec is not None
        body.visual_style = spec.id
        if body.quality_tier is None and spec.default_quality_tier is not None:
            body.quality_tier = spec.default_quality_tier
        style_snapshot = spec.to_snapshot()

    if body.quality_tier is not None:
        tenant = db.get(Tenant, tenant_id)
        plan_name = tenant.plan if tenant is not None else None
        try:
            visual_styles.check_plan_allows_tier(get_settings(), plan_name, body.quality_tier)
        except visual_styles.TierNotAllowedError as exc:
            db.rollback()
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    return style_snapshot


def _resolve_character(tenant_id: uuid.UUID, body: JobCreate) -> dict:
    """Validate ownership + trained status of `body.character_id`, apply default_voice if unset, return snapshot."""
    from video_studio import characters as ch

    assert body.character_id is not None
    try:
        char = ch.get_character(ch.characters_root(get_settings().data_dir), tenant_id, body.character_id)
    except ch.CharacterNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if char.training_status != "ready" or not char.identity_hash:
        raise _unprocessable(
            "character_id",
            "character is not trained yet; run POST /v1/characters/{id}/train first",
        )
    if (
        body.voice is None
        and char.default_voice
        and body.voiceover_upload_id is None
        and not (body.source is not None and body.source.kind == "audio")
    ):
        body.voice = char.default_voice
    return {
        "id": str(char.character_id),
        "name": char.name,
        "kind": char.kind,
        "rig_id": char.rig_id,
        "training_version": char.training_version,
        "identity_hash": char.identity_hash,
        "pose_sheet_sha256": char.pose_sheet_sha256,
        "rights_basis": char.rights_basis,
        "depicts_real_person": char.depicts_real_person,
    }


def _fill_preset_defaults(body: "JobCreate | BatchCreate", defaults_by_kind: dict[str, dict]) -> None:
    """Apply preset, then brand-kit defaults onto unset request fields in place and check cross-field rules."""
    from video_studio.templates import PACK_TRANSITIONS

    for kind in ("preset", "brand_kit"):
        defaults = dict(defaults_by_kind.get(kind) or {})
        if not defaults:
            continue
        if getattr(body, "voiceover_upload_id", None) is not None or (
            getattr(body, "source", None) is not None and body.source.kind == "audio"
        ):
            defaults.pop("voice", None), defaults.pop("speed", None)
        if isinstance(defaults.get("caption_font"), str):
            defaults["caption_font"] = uuid.UUID(defaults["caption_font"])
        for key, value in defaults.items():
            if not hasattr(body, key):
                continue
            if key in ("template", "transition", "effects"):
                if key not in body.model_fields_set:
                    setattr(body, key, value)
            elif getattr(body, key) is None:
                setattr(body, key, value)
    if body.transition in PACK_TRANSITIONS and not body.effects:
        raise _unprocessable("transition", "this transition comes from the effects pack; it needs effects on")
    if body.caption_emoji is not None and body.caption_style is None and getattr(body, "channel_id", None) is None:
        raise _unprocessable("caption_emoji", "caption_emoji needs a caption_style (none set here or on the preset)")


def _brand_kit_store_snapshot(kit, *, requested: str | None = None) -> dict:
    snap: dict = {
        "id": str(kit.kit_id),
        "name": kit.name,
        "slug": kit.slug,
        "kind": "brand_kit",
        "source": "brand_kit_store",
        "has_logo": kit.logo is not None,
        "has_font": kit.font is not None,
        "has_intro": kit.intro_clip is not None,
        "has_outro": kit.outro_clip is not None,
    }
    if requested is not None:
        snap["requested"] = requested
    return snap


def _apply_presets(db: Session, tenant_id: uuid.UUID, body: "JobCreate | BatchCreate") -> dict:
    """Fill the request's unset options from its preset, then its brand kit, in place; return the {preset, brand_kit}
    snapshots the job stores. A wrong id or the wrong kind of row is 404 (as is another tenant's)."""
    from video_studio import brand_kit as bk
    from video_studio import presets

    snapshots: dict = {}
    defaults_by_kind: dict[str, dict] = {}
    if body.preset_id is not None:
        row = presets.owned(db, tenant_id, body.preset_id, "preset")
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "preset not found")
        defaults_by_kind["preset"] = presets.job_defaults(row)
        snapshots["preset"] = presets.snapshot(row)

    brand_kit_attr = getattr(body, "brand_kit", None)
    if brand_kit_attr == "default":
        try:
            kit = bk.get_default_brand_kit(bk.brand_kit_root(get_settings().data_dir), tenant_id)
        except bk.BrandKitNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        snapshots["brand_kit"] = _brand_kit_store_snapshot(kit, requested="default")
    else:
        wanted_bk = body.brand_kit_id or (brand_kit_attr if isinstance(brand_kit_attr, uuid.UUID) else None)
        if wanted_bk is not None:
            row = presets.owned(db, tenant_id, wanted_bk, "brand_kit")
            if row is not None:
                defaults_by_kind["brand_kit"] = presets.job_defaults(row)
                snapshots["brand_kit"] = presets.snapshot(row)
            else:
                try:
                    kit = bk.get_brand_kit(bk.brand_kit_root(get_settings().data_dir), tenant_id, wanted_bk)
                except bk.BrandKitNotFoundError as exc:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "brand kit not found") from exc
                snapshots["brand_kit"] = _brand_kit_store_snapshot(kit)

    _fill_preset_defaults(body, defaults_by_kind)
    if defaults_by_kind:
        snapshots["_preset_defaults"] = defaults_by_kind
    return snapshots


def _apply_channel(
    db: Session,
    tenant_id: uuid.UUID,
    body: JobCreate,
    version: int | None = None,
    saved_presets: dict | None = None,
) -> dict:
    """Fill the request's unset production options from the channel profile's current version, in place, and
    return the snapshot the job stores. The job keeps these values even if the profile is edited later."""
    from video_studio import brand_kit as bk
    from video_studio import channels

    profile = channels.owned(db, tenant_id, body.channel_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
    from video_studio.db import ChannelProfileVersion

    if version is None:
        row = channels.current_version(db, profile)
    else:
        row = db.get(ChannelProfileVersion, (profile.id, version))
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "the channel version this request first used no longer exists")
    config = channels.ChannelConfig.model_validate(row.config)
    defaults = config.job_defaults()
    if body.voiceover_upload_id is not None or (body.source is not None and body.source.kind == "audio"):
        defaults.pop("voice", None), defaults.pop("speed", None)
    channel_brand_kit_id = defaults.pop("brand_kit_id", None)
    for key, value in defaults.items():
        if getattr(body, key) is None:
            setattr(body, key, value)
    if body.caption_style is not None and body.caption_style.strip().lower() == "auto" and config.niche:
        from video_studio.caption_styles import get_style

        body.caption_style = get_style("auto", niche=config.niche).id
    if config.template is not None and "template" not in body.model_fields_set:
        body.template = config.template
    if channel_brand_kit_id is not None and body.brand_kit_id is None and body.brand_kit is None:
        body.brand_kit_id = channel_brand_kit_id
        if saved_presets is not None and "brand_kit" not in saved_presets:
            try:
                kit = bk.get_brand_kit(bk.brand_kit_root(get_settings().data_dir), tenant_id, channel_brand_kit_id)
                snap = _brand_kit_store_snapshot(kit)
                snap["from_channel"] = True
                saved_presets["brand_kit"] = snap
            except bk.BrandKitNotFoundError:
                pass
    if body.caption_emoji is not None and body.caption_style is None:
        raise _unprocessable("caption_emoji", "caption_emoji needs a caption_style (none set here or on the channel)")
    return channels.job_snapshot(profile, row)


def _require_lower_thirds_brand_kit(body: JobCreate, saved_presets: dict) -> None:
    """Require the same resolved brand_kit_store snapshot that the worker needs to render lower thirds."""
    if not body.lower_thirds:
        return
    bk_meta = saved_presets.get("brand_kit")
    if not isinstance(bk_meta, dict) or bk_meta.get("source") != "brand_kit_store" or not bk_meta.get("id"):
        raise _unprocessable(
            "lower_thirds",
            "lower_thirds requires an existing tenant brand kit from /v1/brand-kits",
        )


def _unprocessable(field: str, msg: str) -> HTTPException:
    """Same shape as a body validation error, so clients handle every bad field the same way."""
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT, [{"type": "value_error", "loc": ["body", field], "msg": msg}]
    )


def _check_source(
    db: Session,
    tenant_id: uuid.UUID,
    spec: SourceInputSpec,
    *,
    lock: bool = True,
) -> tuple[str | None, int | None]:
    """Validate a multimodal `source` input at admission; enforces netguard SSRF rules and 404 tenant isolation."""
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import upload_kind
    from video_studio.usage import plan_for

    if isinstance(spec, ArticleUrlSource):
        try:
            validate_article_url(spec.url)
        except SourceInputValidationError as exc:
            if lock:
                db.rollback()
            raise _unprocessable("source", str(exc)) from exc
        return None, None

    if isinstance(spec, SocialPostSource):
        try:
            extract_social_post_source(spec.text, author_handle=spec.author_handle, platform=spec.platform)
        except SourceInputValidationError as exc:
            if lock:
                db.rollback()
            raise _unprocessable("source", str(exc)) from exc
        return None, None

    if isinstance(spec, (PdfUploadSource, AudioUploadSource)):
        try:
            uid = uuid.UUID(spec.upload_id)
        except ValueError as exc:
            if lock:
                db.rollback()
            raise _unprocessable("source", "source.upload_id must be a valid UUID") from exc
        stmt = select(Upload).where(Upload.id == uid, Upload.tenant_id == tenant_id)
        if lock:
            stmt = stmt.with_for_update()
        upload = db.execute(stmt).scalar_one_or_none()
        if upload is None or upload.deleted_at is not None or upload.status == UploadStatus.DELETED:
            if lock:
                db.rollback()
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source upload not found")
        if upload.status != UploadStatus.READY:
            if lock:
                db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, f"source upload is {upload.status.value}, not ready")
        actual_kind = upload_kind(upload.filename)
        if isinstance(spec, PdfUploadSource):
            if actual_kind != "pdf":
                if lock:
                    db.rollback()
                raise _unprocessable("source", "this upload is not a PDF; upload a .pdf file")
            return upload.filename, None
        if actual_kind != "audio":
            if lock:
                db.rollback()
            raise _unprocessable("source", "this upload is not audio; upload a .wav, .mp3, .m4a or .flac file")
        max_ms = plan_for(db.get(Tenant, tenant_id)).max_video_seconds * 1000
        if (upload.duration_ms or 0) > max_ms:
            if lock:
                db.rollback()
            raise _unprocessable(
                "source",
                f"the audio upload is {(upload.duration_ms or 0) / 1000:.1f} s; "
                f"your plan allows up to {max_ms // 1000} s",
            )
        return upload.filename, upload.duration_ms

    if lock:
        db.rollback()
    raise _unprocessable("source", "unsupported source kind")


def _check_voiceover(
    db: Session, tenant_id: uuid.UUID, upload_id: uuid.UUID, template: str, *, tail_ms: int | None = None
) -> None:
    """The voiceover must be the caller's ready audio upload, fit the plan's video length with the template's
    closing hold, and this server must have speech recognition (its words time the captions)."""
    from video_studio import voiceover
    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import is_audio
    from video_studio.templates import get_template
    from video_studio.usage import plan_for

    # Locked so the expiry sweep cannot delete it between this check and the job's commit.
    upload = db.execute(
        select(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id).with_for_update()
    ).scalar_one_or_none()
    if upload is None:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "voiceover upload not found")
    if upload.status != UploadStatus.READY:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"voiceover upload is {upload.status.value}, not ready")
    problem = None
    max_ms = plan_for(db.get(Tenant, tenant_id)).max_video_seconds * 1000
    resolved_tail_ms = tail_ms if tail_ms is not None else get_template(template).tail_ms
    if not is_audio(upload.filename):
        problem = "this upload is a video; a voiceover is a .wav, .mp3, .m4a or .flac upload"
    elif (upload.duration_ms or 0) + resolved_tail_ms > max_ms:
        problem = (
            f"the voiceover is {upload.duration_ms / 1000:.1f} s; with the template's {resolved_tail_ms} ms "
            f"closing hold the video would pass your plan's {max_ms // 1000} s limit"
        )
    elif not voiceover.asr_available():
        problem = "voiceovers need speech recognition, which is not installed on this server (the asr extra)"
    if problem:
        db.rollback()
        raise _unprocessable("voiceover_upload_id", problem)


def _upload_job(db: Session, tenant_id: uuid.UUID, body: JobCreate, idempotency_key: str | None) -> Job:
    """A captioning job for a ready upload owned by the caller. The upload's file name becomes the job's title."""
    from pathlib import PurePath

    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import is_audio, upload_kind

    # Locked so the expiry sweep cannot delete it between this check and the job's commit.
    upload = db.execute(
        select(Upload).where(Upload.id == body.source_upload_id, Upload.tenant_id == tenant_id).with_for_update()
    ).scalar_one_or_none()
    if upload is None:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if upload.status != UploadStatus.READY:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status.value}, not ready")
    if upload_kind(upload.filename) == "pdf":
        db.rollback()
        raise _unprocessable("source_upload_id", "this upload is a PDF; pass it in source")
    if upload_kind(upload.filename) == "image":
        db.rollback()
        raise _unprocessable("source_upload_id", "captioning requires a video upload")
    if is_audio(upload.filename):
        db.rollback()
        raise _unprocessable("source_upload_id", "this upload is audio; pass it as voiceover_upload_id with a topic")
    options = body.captions or CaptionOptions()
    for m in options.broll_manual:
        if m.asset_upload_id:
            from video_studio.broll_compositor import (
                BrollResourceNotFoundError,
                BrollValidationError,
                check_upload_for_tenant,
            )

            try:
                check_upload_for_tenant(db, tenant_id, m.asset_upload_id, require_video=True)
            except BrollResourceNotFoundError as exc:
                db.rollback()
                raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found") from exc
            except BrollValidationError as exc:
                db.rollback()
                msg = str(exc)
                if "not ready" in msg:
                    raise HTTPException(status.HTTP_409_CONFLICT, msg) from exc
                raise _unprocessable("captions.broll_manual", msg) from exc
    title = " ".join(PurePath(upload.filename).stem.replace("_", " ").split())[:500]
    return Job(
        tenant_id=tenant_id,
        topic=title if len(title) >= 3 else "Uploaded video",
        template=options.style,
        source_upload_id=upload.id,
        options=options.model_dump(),
        idempotency_key=idempotency_key,
    )


class ScriptCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    # The user's own script (same markup as POST /v1/jobs `script`); returned as the words to speak.
    script: str | None = Field(default=None, max_length=5000)

    @field_validator("topic")
    @classmethod
    def _clean(cls, v: str) -> str:
        return JobCreate._clean(v)

    @field_validator("script")
    @classmethod
    def _valid_script(cls, v: str | None) -> str | None:
        return JobCreate._valid_script(v)


class ScriptOut(BaseModel):
    title: str
    # The words to narrate, markup removed: one sentence per line of `sentences`, joined with spaces in `text`.
    text: str
    sentences: list[str]
    provider: str


@app.post("/v1/scripts", response_model=ScriptOut)
def write_script(body: ScriptCreate, tenant_id: TenantId, db: DbSession) -> ScriptOut:
    """The narration a topic job would speak, without starting a job. The dashboard's "Voicebox on this computer"
    mode sends it to the user's own Voicebox from the browser, then uploads the speech as a voiceover
    (POST /v1/uploads, then POST /v1/jobs `voiceover_upload_id`). Nothing is stored.

    A voiceover is not fact-checked, so a medical topic or script is refused here (422) as the job would be.
    Writing a topic calls the paid script model, so it counts against the plan's monthly LLM budget (429 when used
    up); your own script makes no model call and is not counted."""
    from video_studio.llm_budget import spend_llm_call
    from video_studio.pipeline import build_script_provider
    from video_studio.providers.base import ProviderError
    from video_studio.research import unresearched_medical
    from video_studio.script_text import CustomScriptProvider

    settings = get_settings()
    guarded = settings.research != "off"

    def refuse_medical(texts: list[str]) -> None:
        why = unresearched_medical(texts) if guarded else None
        if why:
            raise _unprocessable(
                "script" if body.script is not None else "topic",
                f"This is about a medical subject ({why}). A voiceover from your own Voicebox is not fact-checked, "
                "so medical ones are refused. Pick a built-in voice instead and the script is researched for you.",
            )

    refuse_medical([body.topic])
    if body.script is None:
        spend_llm_call(db, tenant_id, "script")
    try:
        provider = CustomScriptProvider(body.script) if body.script is not None else build_script_provider(settings)
        result = provider.generate(body.topic)
    except ProviderError as exc:
        if body.script is not None:
            raise _unprocessable("script", str(exc)) from exc
        # The writer's own errors can name server settings, so the caller gets a plain message.
        log.warning("script writer failed: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the script could not be written right now; try again in a minute"
        ) from exc
    sentences = [" ".join(s.split()) for s in result.sentences if s.strip()]
    if not sentences:
        raise _unprocessable("topic", "no script could be written for this topic")
    refuse_medical([result.title, *sentences])
    audit("script.written", provider=provider.name, sentences=len(sentences))
    return ScriptOut(title=result.title, text=" ".join(sentences), sentences=sentences, provider=provider.name)


@app.get("/v1/analytics")
def analytics(tenant_id: TenantId, db: DbSession, days: Annotated[int, Query(ge=1, le=365)] = 30) -> dict:
    from datetime import timedelta

    from video_studio.analytics import JobRow, summarize
    from video_studio.post_analytics import summarize_tenant_post_stats

    now = utcnow()
    jobs = db.execute(
        select(Job).where(Job.tenant_id == tenant_id, Job.created_at >= now - timedelta(days=days))
    ).scalars()
    rows = [
        JobRow(
            status=j.status.value,
            template=j.template,
            created_at=j.created_at,
            started_at=j.started_at,
            finished_at=j.finished_at,
            duration_ms=(j.result or {}).get("duration_ms"),
            attempts=j.attempts,
            batch_id=str(j.batch_id) if j.batch_id else None,
            source_job_id=str(j.source_job_id) if j.source_job_id else None,
        )
        for j in jobs
    ]
    out = summarize(rows, now, days)
    post_stats = summarize_tenant_post_stats(db, tenant_id, now=now, days=days)
    out["posts"] = post_stats["posts"]
    out["post_totals"] = post_stats["totals"]
    out["by_platform"] = post_stats["by_platform"]
    out["post_daily"] = post_stats["daily"]
    return out


@app.get("/v1/account")
def account(tenant_id: TenantId, db: DbSession) -> dict:
    """The caller's tenant, plan limits and usage in the current billing period."""
    from video_studio.quotas import allowed_resolutions_for_plan, next_period_start
    from video_studio.usage import current_usage, plan_for

    tenant = db.get(Tenant, tenant_id)
    plan, usage = plan_for(tenant), current_usage(db, tenant, utcnow())
    return {
        "tenant_id": str(tenant.id),
        "name": tenant.name,
        "plan": plan.name,
        "status": tenant.billing_status,
        "billing_status": tenant.billing_status,
        "limits": {
            "monthly_render_seconds": plan.monthly_render_seconds,
            "max_concurrent_jobs": plan.max_concurrent_jobs,
            "max_video_seconds": plan.max_video_seconds,
            "max_upload_bytes": plan.max_upload_bytes,
            "max_upload_seconds": plan.max_upload_seconds,
            "max_upload_storage_bytes": plan.max_upload_storage_bytes,
            "max_export_resolution": plan.max_export_resolution,
            "allowed_export_resolutions": list(allowed_resolutions_for_plan(plan)),
        },
        "usage": {
            "period_start": usage.period_start.isoformat(),
            "period_end": next_period_start(usage.period_start, tenant.created_at.day).isoformat(),
            "render_seconds_used": usage.render_seconds_used,
            "jobs_running": usage.jobs_running,
        },
    }


@app.get("/v1/visuals")
def visuals(_tenant_id: TenantId) -> dict:
    """The per-job visuals choices ("ai" | "stock"), the default a job gets, and a cost note for each."""
    from video_studio.pipeline import visuals_catalog

    return visuals_catalog(get_settings())


@app.get("/v1/transitions")
def transitions(_tenant_id: TenantId) -> list[dict]:
    """Names accepted by POST /v1/jobs `transition`."""
    from video_studio.templates import transition_catalog

    return transition_catalog()


def _voice_problem(problem: str, voice: str | None) -> HTTPException:
    # Same shape as a body validation error, so clients handle every bad field the same way. The voice itself is
    # never repeated back: `problem` describes the rule, not the value.
    return _unprocessable("voice", problem)


def _check_voice(db: Session, tenant_id: uuid.UUID, voice: str | None) -> None:
    from video_studio import voice_cloning, voicebox
    from video_studio.providers.base import ProviderError
    from video_studio.voices import check_choice

    if voice is not None and voice.startswith(voice_cloning.CUSTOM_PREFIX):
        uid = voice_cloning.custom_voice_uuid(voice)
        if uid is None or voice_cloning.get_owned_voice(db, tenant_id, uid) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "custom voice not found")
        return
    try:
        if voice is not None and voice.startswith(voicebox.PREFIX):
            problem = voicebox.check_choice(get_settings(), db, tenant_id, voice)
        elif voice is not None and voice.startswith("fish:"):
            problem = check_choice(get_settings(), voice, tenant_id=tenant_id)
        else:
            problem = check_choice(get_settings(), voice)
    except ProviderError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if problem:
        raise _voice_problem(problem, voice)


@app.get("/v1/voices")
def list_voices(tenant_id: TenantId, db: DbSession) -> JSONResponse:
    """List the server's narration voices and this tenant's Fish, Voicebox and custom voices.
    A Voicebox listing failure is reported in X-Voicebox-Error."""
    from video_studio import voice_cloning, voicebox
    from video_studio.providers.base import ProviderError
    from video_studio.voices import installed

    settings = get_settings()
    try:
        out = [{**v.to_dict(), "provider": "kokoro"} for v in installed(settings)]
    except ProviderError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    headers = {}
    if settings.tts_provider == "fish_audio":
        from video_studio.providers.fish_audio_tts import fish_catalog

        out += [
            {"id": f"fish:{ref}", "name": name, "provider": "fish_audio"}
            for ref, name in fish_catalog(settings, tenant_id).items()
        ]
    conn = voicebox.get_connection(db, tenant_id)
    if conn is not None:
        try:
            out += [voicebox.voice_entry(p) for p in voicebox.profiles_for(settings, conn)]
        except ProviderError as exc:
            log.info("voicebox profiles unavailable: %s", exc)
            headers["X-Voicebox-Error"] = str(exc)[:300].encode("ascii", "replace").decode()
    out += [voice_cloning.voice_entry(v) for v in voice_cloning.list_tenant_voices(db, tenant_id)]
    return JSONResponse(out, headers=headers)


@app.get("/v1/voices/{voice_id}/preview", response_class=FileResponse)
def voice_preview(
    voice_id: Annotated[str, PathParam(max_length=80)], tenant_id: TenantId, db: DbSession
) -> FileResponse:
    """A short WAV of the voice reading a sample line. Rendered once per voice, then served from the cache
    (Voicebox and custom voice previews are cached per tenant)."""
    from video_studio import voice_cloning, voicebox
    from video_studio.providers.base import ProviderError
    from video_studio.voices import find, preview

    settings = get_settings()
    if voice_id.startswith(voice_cloning.CUSTOM_PREFIX):
        uid = voice_cloning.custom_voice_uuid(voice_id)
        row = voice_cloning.get_owned_voice(db, tenant_id, uid) if uid is not None else None
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "voice not found")
        try:
            path = voice_cloning.ensure_voice_preview(settings, row, db=db)
        except ProviderError as exc:
            log.warning("custom voice preview %s failed: %s", voice_id, exc)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "voice preview could not be rendered") from exc
        return FileResponse(
            path, media_type="audio/wav", filename=f"{row.id}.wav", headers={"Cache-Control": "private, max-age=3600"}
        )
    if voice_id.startswith(voicebox.PREFIX):
        pid = voicebox.profile_id_of(voice_id)
        conn = voicebox.get_connection(db, tenant_id)
        if pid is None or conn is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "voice not found")
        try:
            path = voicebox.preview(settings, conn, pid)
        except LookupError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "voice not found") from exc
        except ProviderError as exc:
            log.info("voicebox preview %s failed: %s", voice_id, exc)  # the detail (host, upstream body) stays here
            detail = "the Voicebox could not make this preview; retry later"
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail) from exc
        return FileResponse(
            path, media_type="audio/wav", filename=f"{pid}.wav", headers={"Cache-Control": "private, max-age=3600"}
        )
    try:
        voice = find(settings, voice_id)
        if voice is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "voice not found")
        path = preview(settings, voice)
    except ProviderError as exc:
        log.warning("voice preview %s failed: %s", voice_id, exc)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "voice preview could not be rendered") from exc
    return FileResponse(
        path, media_type="audio/wav", filename=f"{voice.id}.wav", headers={"Cache-Control": "private, max-age=86400"}
    )


class VoiceboxSettings(BaseModel):
    base_url: str = Field(min_length=8, max_length=2048)
    # Omit to keep the stored token; null or "" removes it. Never returned by GET.
    token: str | None = Field(default=None, max_length=4096, repr=False)


class VoiceboxOut(BaseModel):
    base_url: str
    has_token: bool
    created_at: datetime
    updated_at: datetime


def _voicebox_out(conn) -> VoiceboxOut:
    return VoiceboxOut(
        base_url=conn.base_url,
        has_token=bool(conn.token_sealed),
        created_at=conn.created_at,
        updated_at=conn.updated_at,
    )


@app.get("/v1/integrations/voicebox", response_model=VoiceboxOut)
def get_voicebox(tenant_id: TenantId, db: DbSession) -> VoiceboxOut:
    from video_studio import voicebox

    conn = voicebox.get_connection(db, tenant_id)
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no Voicebox connection")
    return _voicebox_out(conn)


@app.put("/v1/integrations/voicebox", response_model=VoiceboxOut)
def put_voicebox(body: VoiceboxSettings, tenant_id: TenantId, db: DbSession) -> VoiceboxOut:
    """Connect (or change) the tenant's own Voicebox server. The URL must be https on a public address."""
    from video_studio import voicebox
    from video_studio.db import VoiceboxConnection
    from video_studio.providers.base import ProviderError
    from video_studio.providers.voicebox import check_public, normalize_base_url
    from video_studio.tenant_secrets import SecretError, seal

    try:
        url = normalize_base_url(body.base_url)
    except ValueError as exc:
        raise _unprocessable("base_url", str(exc)) from exc
    try:
        check_public(url)
    except ProviderError as exc:
        # The host and the address it resolved to stay in the server log; the caller gets the rule only.
        what = "base_url host cannot be resolved" if exc.retryable else "base_url resolves to a non-public address"
        raise _unprocessable("base_url", f"{what}; Video Studio only connects to public https addresses") from exc
    conn = voicebox.get_connection(db, tenant_id)
    if conn is None:
        conn = VoiceboxConnection(tenant_id=tenant_id, base_url=url)
        db.add(conn)
    conn.base_url, conn.updated_at = url, utcnow()
    if "token" in body.model_fields_set:
        token = (body.token or "").strip()
        try:
            conn.token_sealed = seal(get_settings().signing_secret, tenant_id, token) if token else None
        except SecretError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    db.commit()
    voicebox.forget(tenant_id)
    audit("voicebox.connected", host=voicebox.client_host(conn), authenticated=bool(conn.token_sealed))
    return _voicebox_out(conn)


@app.delete("/v1/integrations/voicebox", status_code=status.HTTP_204_NO_CONTENT)
def delete_voicebox(tenant_id: TenantId, db: DbSession) -> None:
    from video_studio import voicebox

    conn = voicebox.get_connection(db, tenant_id)
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no Voicebox connection")
    db.delete(conn)
    db.commit()
    voicebox.forget(tenant_id)
    audit("voicebox.disconnected")


@app.post("/v1/integrations/voicebox/test")
def test_voicebox(tenant_id: TenantId, db: DbSession) -> dict:
    """Call the saved Voicebox's /health and list its profiles. Always 200 when a connection exists: `ok` says
    whether it worked and `error` why not, so the dashboard can show the reason."""
    from video_studio import voicebox
    from video_studio.providers.base import ProviderError

    conn = voicebox.get_connection(db, tenant_id)
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no Voicebox connection")
    settings = get_settings()
    host = voicebox.client_host(conn)
    try:
        client = voicebox.client_for(settings, conn)
        try:
            health = client.health()
        finally:
            client.close()
        profiles = voicebox.profiles_for(settings, conn, refresh=True)
    except ProviderError as exc:
        return {"ok": False, "host": host, "error": str(exc), "retryable": exc.retryable}
    return {"ok": True, "host": host, **health, "profiles": len(profiles)}


@app.get("/v1/jobs", response_model=list[JobOut])
def list_jobs(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: datetime | None = None,
    quarantined: bool | None = None,
    status: JobStatus | None = None,
) -> list[JobOut]:
    if quarantined is True:
        from video_studio.jobs import list_quarantined_jobs

        jobs = list_quarantined_jobs(db, tenant_id, limit=limit, before=before)
        if status is not None:
            jobs = [j for j in jobs if j.status == status]
        return [_out(j) for j in jobs]
    q = select(Job).where(Job.tenant_id == tenant_id)
    if before:
        q = q.where(Job.created_at < before)
    if status is not None:
        q = q.where(Job.status == status)
    if quarantined is False:
        from video_studio.jobs import is_quarantined

        jobs = db.execute(q.order_by(Job.created_at.desc())).scalars()
        out: list[JobOut] = []
        for j in jobs:
            if not is_quarantined(j):
                out.append(_out(j))
                if len(out) >= limit:
                    break
        return out
    jobs = db.execute(q.order_by(Job.created_at.desc()).limit(limit)).scalars()
    return [_out(j) for j in jobs]


@app.get("/v1/jobs/dead-letter", response_model=list[JobOut])
def list_dead_letter_jobs(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: datetime | None = None,
) -> list[JobOut]:
    """List this tenant's poison-pill jobs quarantined after exhausting worker-lost attempts."""
    from video_studio.jobs import list_quarantined_jobs

    return [_out(j) for j in list_quarantined_jobs(db, tenant_id, limit=limit, before=before)]


@app.get("/v1/jobs/dead-letter/{job_id}", response_model=JobOut)
def get_dead_letter_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Inspect one quarantined dead-letter job owned by this tenant."""
    from video_studio.jobs import is_quarantined

    job = _owned_job(db, tenant_id, job_id)
    if not is_quarantined(job):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "quarantined job not found")
    return _out(job)


# Callers that wait on a job hold a worker thread each, so only this many may wait at once; a caller past the limit
# gets the job's state at once and asks again.
MAX_WAIT_S = 30
_WAITERS = threading.BoundedSemaphore(4)


@app.get("/v1/jobs/{job_id}", response_model=JobOut)
def get_job(
    job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    wait_s: Annotated[
        int, Query(ge=0, le=MAX_WAIT_S, description="hold the request until the job ends, up to this long")
    ] = 0,
) -> JobOut:
    job = _owned_job(db, tenant_id, job_id)
    if wait_s and job.status not in TERMINAL and _WAITERS.acquire(blocking=False):
        db.close()  # release the pooled connection completely before sleeping
        try:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                time.sleep(0.5)
                with session_scope() as poll:
                    if poll.scalar(select(Job.status).where(Job.id == job_id)) in TERMINAL:
                        break
        finally:
            _WAITERS.release()
        with session_scope() as fresh:
            return _out(_owned_job(fresh, tenant_id, job_id))
    return _out(job)


@app.post("/v1/jobs/{job_id}/cancel", response_model=JobOut)
def cancel_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobOut:
    job = db.execute(
        select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is already {job.status.value}")
    confirmed = True
    if job.agent_run_id is not None and job.kind == "studio_agent_edit":
        from video_studio.studio.agent_job import interrupt_job

        confirmed = interrupt_job(db, get_settings(), job)
    if job.kind == "studio_drive_import":
        from video_studio.studio.drive_import import stop_pending

        stop_pending(db, job)
    job.cancel_requested = True
    if job.status == JobStatus.QUEUED and confirmed:
        if job.kind == "owned_composition":
            from video_studio.studio.owned_composition import discard_unpublished as discard_cut

            discard_cut(db, job, get_settings().data_dir)
        if job.kind == "studio_import" and (job.options or {}).get("_composition"):
            from video_studio.studio.comp_import import discard_unpublished

            discard_unpublished(db, job, get_settings())
        if (job.options or {}).get("_direct_artifact") and job.stage in {"awaiting_upload", "receiving_upload"}:
            from video_studio.direct_upload import release_pending

            release_pending(db, job)
        job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
    db.commit()
    if job.status == JobStatus.CANCELLED:
        from video_studio.job_events import publish_job_event

        publish_job_event(
            job.id,
            "job.cancelled",
            status="cancelled",
            stage=job.stage,
            progress=float(job.progress or 0.0),
            detail=job.detail,
        )
    audit("job.cancel_requested", job_id=str(job.id), status=job.status.value)
    return _out(job)


class JobRequeueRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        return cleaned or None


@app.post("/v1/jobs/{job_id}/requeue", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def requeue_job(
    job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: JobRequeueRequest | None = None,
) -> JobOut:
    """Requeue a quarantined dead-letter job owned by this tenant with a fresh attempt budget."""
    from video_studio.job_events import publish_job_event
    from video_studio.jobs import requeue_quarantined
    from video_studio.worker import enqueue

    _require_storage()
    reason = body.reason if body is not None else None
    try:
        job, snapshot = requeue_quarantined(db, tenant_id, job_id, reason=reason)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    db.commit()
    try:
        enqueue(job.id)
    except Exception as exc:
        log.exception("requeue enqueue failed for job %s", job.id)
        for field_name, prev_value in snapshot.items():
            setattr(job, field_name, prev_value)
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc
    db.refresh(job)
    publish_job_event(
        job.id,
        "job.queued",
        status="queued",
        stage=job.stage,
        progress=float(job.progress or 0.0),
        detail=job.detail,
    )
    q_info = (job.options or {}).get("_quarantine") or {}
    audit(
        "job.dlq_requeued",
        job_id=str(job.id),
        requeued_count=q_info.get("requeued_count", 1),
        **({"reason": reason} if reason else {}),
    )
    return _out(job)


MAX_BATCH = 50


class BatchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    topics: list[str] = Field(min_length=1, max_length=MAX_BATCH)
    template: str = "bold"
    voice: VoiceId = None
    speed: Speed = None
    visuals: Visuals = None
    transition: str = "auto"
    effects: bool = True
    music: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    preset_id: uuid.UUID | None = None
    brand_kit_id: uuid.UUID | None = None
    visual_style: VisualStyleRef = Field(default=None, validation_alias=AliasChoices("visual_style", "style"))
    quality_tier: QualityTier = Field(default=None, validation_alias=AliasChoices("quality_tier", "model_tier"))

    @field_validator("name")
    @classmethod
    def _name_has_text(cls, name: str) -> str:
        if not name.strip():
            raise ValueError("name must not be blank")
        return name

    @field_validator("topics")
    @classmethod
    def _clean_topics(cls, topics: list[str]) -> list[str]:
        cleaned = [" ".join(t.split()) for t in topics]
        bad = [i for i, t in enumerate(cleaned) if not 3 <= len(t) <= 500]
        if bad:
            raise ValueError(f"topics at positions {bad} must be 3-500 characters")
        return cleaned

    _check_template = field_validator("template")(JobCreate._known_template.__func__)
    _check_transition = field_validator("transition")(JobCreate._known_transition.__func__)
    _check_caption_style = field_validator("caption_style")(JobCreate._known_caption_style.__func__)
    _check_music = field_validator("music")(JobCreate._valid_music.__func__)

    @model_validator(mode="after")
    def _batch_cross_fields(self) -> "BatchCreate":
        from video_studio.templates import PACK_TRANSITIONS

        if self.transition in PACK_TRANSITIONS and not self.effects:
            raise ValueError("this transition comes from the effects pack; it needs effects on")
        saved = self.preset_id or self.brand_kit_id
        if self.caption_emoji is not None and self.caption_style is None and saved is None:
            raise ValueError("caption_emoji needs a caption_style")
        return self

    def job_options(self) -> dict:
        opts: dict = {}
        for k, v in (
            ("voice", self.voice),
            ("speed", self.speed),
            ("visuals", self.visuals),
            ("music", self.music),
            ("caption_style", self.caption_style),
            ("caption_font", str(self.caption_font) if self.caption_font else None),
            ("caption_emoji", self.caption_emoji),
        ):
            if v is not None:
                opts[k] = v
        if self.transition != "auto":
            opts["transition"] = self.transition
        if not self.effects:
            opts["effects"] = False
        return opts


class BatchOut(BaseModel):
    id: uuid.UUID
    name: str
    template: str
    created_at: datetime
    counts: dict[str, int]
    progress: float
    jobs: list[JobOut]


def _batch_out(batch: Batch, jobs: list[Job]) -> BatchOut:
    counts = {s.value: sum(j.status == s for j in jobs) for s in JobStatus}
    progress = sum(j.progress for j in jobs) / len(jobs) if jobs else 0.0
    return BatchOut(
        id=batch.id,
        name=batch.name,
        template=batch.template,
        created_at=batch.created_at,
        counts=counts,
        progress=round(progress, 4),
        jobs=[_out(j) for j in jobs],
    )


@app.post("/v1/batches", status_code=status.HTTP_202_ACCEPTED, response_model=BatchOut)
def create_batch(body: BatchCreate, tenant_id: TenantId, db: DbSession) -> BatchOut:
    """Queue one job per topic. Workers start at most the plan's concurrency limit at once (the rest wait
    in the queue); a batch that would overrun the queue cap or the monthly budget is rejected whole."""
    from video_studio.templates import TEMPLATES
    from video_studio.usage import bulk_rejection, current_usage, plan_for

    _require_storage()
    saved_presets = _apply_presets(db, tenant_id, body)
    template, tpl_obj = _resolve_template_obj(db, tenant_id, body.template)
    _check_voice(db, tenant_id, body.voice)
    if body.caption_font is not None:
        from video_studio.caption_api import owned_font

        owned_font(db, tenant_id, body.caption_font)
    from video_studio import visual_styles

    batch_style_snapshot: dict | None = None
    resolved_visual_style = body.visual_style
    resolved_quality_tier = body.quality_tier
    if resolved_visual_style is not None:
        try:
            spec = visual_styles.resolve_visual_style(db, tenant_id, resolved_visual_style)
        except visual_styles.VisualStyleNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except visual_styles.UnknownVisualStyleError as exc:
            raise _unprocessable("visual_style", str(exc)) from exc
        assert spec is not None
        resolved_visual_style = spec.id
        if resolved_quality_tier is None and spec.default_quality_tier is not None:
            resolved_quality_tier = spec.default_quality_tier
        batch_style_snapshot = spec.to_snapshot()
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    if resolved_quality_tier is not None:
        try:
            visual_styles.check_plan_allows_tier(get_settings(), tenant.plan, resolved_quality_tier)
        except visual_styles.TierNotAllowedError as exc:
            db.rollback()
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    plan, usage = plan_for(tenant), current_usage(db, tenant, utcnow(), include_reserved=True)
    if reason := bulk_rejection(plan, usage, len(body.topics)):
        db.rollback()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, reason)
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, get_settings(), tenant_id, operation="batches.create", rollback_on_deny=True)
    batch = Batch(tenant_id=tenant_id, name=body.name, template=template)
    db.add(batch)
    db.flush()
    opts: dict = body.job_options()
    if resolved_visual_style is not None:
        opts["visual_style"] = resolved_visual_style
    if resolved_quality_tier is not None:
        opts["quality_tier"] = resolved_quality_tier
    if batch_style_snapshot is not None:
        opts["_visual_style_snapshot"] = batch_style_snapshot
    for snap_key in ("preset", "brand_kit"):
        if snap_key in saved_presets:
            opts[snap_key] = saved_presets[snap_key]
    if template not in TEMPLATES:
        opts["_custom_template"] = tpl_obj.model_dump(mode="json")
    jobs = [
        Job(
            tenant_id=tenant_id,
            topic=t,
            template=template,
            batch_id=batch.id,
            options=dict(opts) if opts else None,
        )
        for t in body.topics
    ]
    db.add_all(jobs)
    db.commit()
    _enqueue_all(db, jobs)
    audit("batch.created", batch_id=str(batch.id), jobs=len(jobs))
    return _batch_out(batch, jobs)


@app.get("/v1/batches/{batch_id}", response_model=BatchOut)
def get_batch(batch_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> BatchOut:
    batch = db.scalar(
        select(Batch).where(Batch.id == batch_id, Batch.tenant_id == tenant_id, Batch.creative_key.is_(None))
    )
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "batch not found")
    jobs = list(db.execute(select(Job).where(Job.batch_id == batch.id).order_by(Job.created_at, Job.id)).scalars())
    return _batch_out(batch, jobs)


# Stage artifacts an edit re-uses; everything render produces is left behind so it runs again.
_EDIT_REUSE = (
    "script.json",
    "media.json",
    "narration.json",
    "media",
    "audio",
    "words.json",
    "research.json",
    "verification.json",
    "description.txt",
    "metadata.json",  # an edit keeps the title and hashtags (no second LLM call); tags, chapters and cover refresh
)


# What a translation of an uploaded video re-uses: everything before the captions stage.
_TRANSLATE_UPLOAD_REUSE = ("media.json", "silences.json", "words.json", "edl.json")


def _link_or_copy(src, dst) -> None:
    """Hardlink unchanged inputs into a child job (no extra disk); copy if the filesystem refuses links."""
    import os
    import shutil

    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _admit_or_429(db: Session, tenant_id: uuid.UUID) -> None:
    from video_studio.usage import admit

    decision = admit(db, tenant_id, utcnow())
    if not decision.allowed:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 60)},
        )


def _derive_job(
    db: Session, tenant_id: uuid.UUID, parent: Job, timeline, event: str, options: dict | None = None, **audit_fields
) -> JobOut:
    """Create a child job that re-renders `timeline`, reusing the parent's script, media and narration."""
    import shutil

    _admit_or_429(db, tenant_id)
    _require_files(parent)
    s = get_settings()
    src = job_dir(s.data_dir, tenant_id, parent.id)
    child = Job(
        tenant_id=tenant_id, topic=parent.topic, template=parent.template, source_job_id=parent.id, options=options
    )
    db.add(child)
    db.flush()
    dst = job_dir(s.data_dir, tenant_id, child.id)
    dst.mkdir(parents=True)
    for name in _EDIT_REUSE:
        if (src / name).is_dir():
            shutil.copytree(src / name, dst / name, copy_function=_link_or_copy)
        elif (src / name).is_file():
            _link_or_copy(src / name, dst / name)
    (dst / "timeline.json").write_text(timeline.model_dump_json(indent=2))
    db.commit()
    _enqueue_all(db, [child])
    audit(event, job_id=str(child.id), source_job_id=str(parent.id), **audit_fields)
    db.refresh(child)
    return _out(child)


def _finished_timeline(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID):
    from video_studio.timeline import Timeline

    parent = _owned_job(db, tenant_id, job_id)
    _require_files(parent)
    if parent.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs can be edited or exported")
    if parent.source_upload_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "videos made from uploads cannot be edited or exported yet")
    path = job_dir(get_settings().data_dir, tenant_id, parent.id) / "timeline.json"
    return parent, Timeline.model_validate_json(path.read_text())


@app.post("/v1/jobs/{job_id}/edits", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def edit_job(job_id: uuid.UUID, body: EditRequest, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Re-render a finished job with edited captions as a new job; script, media and narration are reused."""
    from video_studio.edits import apply_edits

    _require_storage()
    parent, tl = _finished_timeline(db, tenant_id, job_id)
    try:
        edited = apply_edits(tl, body)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    if (job_dir(get_settings().data_dir, tenant_id, parent.id) / "research.json").exists():
        # The child keeps the fact-check report and sources card, so its new captions must pass the same rules.
        from video_studio.research.rules import edited_caption_violations

        texts = [e.text for e in body.captions if e.text is not None]
        problems = edited_caption_violations([c.text for c in tl.captions()], texts)
        if problems:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"this video was fact-checked, and the edited captions break its rules: {'; '.join(problems[:4])}",
            )
    return _derive_job(db, tenant_id, parent, edited, "job.edited", captions=len(body.captions))


class TranslationCreate(BaseModel):
    language: str = Field(description="ISO 639-1 code of the new captions")
    # Your own translation, one line per caption. Without it the server's script model writes them.
    captions: list[str] | None = Field(default=None, min_length=1, max_length=500)
    # Your own translation of an uploaded video's hook title. Ignored without `captions` or without a hook.
    hook: str | None = Field(default=None, max_length=80)
    # VideoLingo-inspired translation quality options (all optional; defaults keep single-pass behavior).
    two_pass: bool = False
    summarize: bool = False
    glossary: list[dict[str, str]] | None = Field(default=None, max_length=200)
    channel_id: uuid.UUID | None = None
    translation_style: str | None = Field(default=None, max_length=200)
    length_fit: bool = False

    @field_validator("language")
    @classmethod
    def _known_language(cls, v: str) -> str:
        from video_studio.translate import CAPTION_LANGUAGES

        if v not in CAPTION_LANGUAGES:
            raise ValueError(f"unknown caption language; choose one of {', '.join(CAPTION_LANGUAGES)}")
        return v

    @field_validator("captions")
    @classmethod
    def _clean_captions(cls, v: list[str] | None) -> list[str] | None:
        from video_studio.translate import MAX_LINE_CHARS, clean_line

        if v is None:
            return None
        lines = [clean_line(line) for line in v]
        for i, line in enumerate(lines):
            if not 1 <= len(line) <= MAX_LINE_CHARS:
                raise ValueError(f"caption {i} must be 1-{MAX_LINE_CHARS} characters after spaces are collapsed")
        return lines


def _translated_text(
    db: Session,
    body: TranslationCreate,
    source: list[str],
    *,
    tenant_id: uuid.UUID | None = None,
    durations_ms: list[int] | None = None,
) -> list[str]:
    """The new lines, from the caller or the server's model, always one for each line in `source`."""
    from video_studio import channels
    from video_studio.providers.base import ProviderError
    from video_studio.translate import GlossaryTerm, NoTranslator, load_glossary, merge_glossaries, translate_lines

    if body.captions is not None:
        if len(body.captions) != len(source):
            raise _unprocessable("captions", f"this video has {len(source)} captions, not {len(body.captions)}")
        return body.captions
    custom_terms: list[GlossaryTerm] = []
    if body.channel_id is not None and tenant_id is not None:
        if channels.owned(db, tenant_id, body.channel_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
        custom_terms.extend(load_glossary(get_settings().data_dir, tenant_id, channel_id=body.channel_id))
    elif tenant_id is not None and (body.two_pass or body.summarize):
        custom_terms.extend(load_glossary(get_settings().data_dir, tenant_id))
    if body.glossary:
        try:
            custom_terms = merge_glossaries(custom_terms, [GlossaryTerm.from_dict(g) for g in body.glossary])
        except ValueError as exc:
            raise _unprocessable("glossary", str(exc)) from exc
    db.rollback()  # a model call can take a minute; hold no connection or row lock through it
    try:
        return translate_lines(
            source,
            body.language,
            get_settings(),
            two_pass=body.two_pass,
            summarize=body.summarize,
            custom_terms=custom_terms,
            style=body.translation_style,
            durations_ms=durations_ms,
            length_fit=body.length_fit,
        )
    except NoTranslator as exc:
        raise _unprocessable("captions", "this server has no translation model; send your own lines") from exc
    except ProviderError as exc:
        # The model's own errors can name server settings, so the caller gets a plain message.
        log.warning("caption translation failed: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the captions could not be translated right now; try again in a minute"
        ) from exc


def _translate_upload_job(db: Session, tenant_id: uuid.UUID, parent: Job, body: TranslationCreate) -> JobOut:
    """A child job that draws translated captions on the parent's cut. Speech recognition and cuts are reused, so
    the child costs only drawing and encoding. The uploaded source must still exist."""
    from video_studio.db import Upload, UploadStatus

    s = get_settings()
    src = job_dir(s.data_dir, tenant_id, parent.id)

    def locked_upload() -> Upload:
        # Locked so the expiry sweep cannot delete it between this check and the job's commit.
        upload = db.execute(
            select(Upload).where(Upload.id == parent.source_upload_id, Upload.tenant_id == tenant_id).with_for_update()
        ).scalar_one_or_none()
        if upload is None or upload.status != UploadStatus.READY:
            db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "the uploaded video is no longer available; upload it again")
        return upload

    locked_upload()
    plan = json.loads((src / "captions.json").read_text())
    source = [" ".join(w["text"] for w in page["words"]) for page in plan["pages"]]
    if not source:
        raise HTTPException(status.HTTP_409_CONFLICT, "this video has no captions to translate")
    durations = [max(1, int(page["end_ms"]) - int(page["start_ms"])) for page in plan["pages"]]
    hook = plan.get("hook")
    new_hook = None
    if hook:
        if body.captions is None:
            lines = _translated_text(db, body, [*source, hook], tenant_id=tenant_id, durations_ms=[*durations, 2000])
            lines, new_hook = lines[:-1], lines[-1][:80]
        else:
            lines = _translated_text(db, body, source, tenant_id=tenant_id, durations_ms=durations)
            new_hook = body.hook or hook
    else:
        lines = _translated_text(db, body, source, tenant_id=tenant_id, durations_ms=durations)
    upload = locked_upload()
    _admit_or_429(db, tenant_id)
    child = Job(
        tenant_id=tenant_id,
        topic=parent.topic,
        template=parent.template,
        source_job_id=parent.id,
        source_upload_id=upload.id,
        options={
            **(parent.options or {}),
            "hook_title": new_hook is not None,
            "hook_text": new_hook,
            "caption_language": body.language,
        },
    )
    db.add(child)
    db.flush()
    dst = job_dir(s.data_dir, tenant_id, child.id)
    dst.mkdir(parents=True)
    for name in _TRANSLATE_UPLOAD_REUSE:
        _link_or_copy(src / name, dst / name)
    (dst / "translation.json").write_text(json.dumps({"language": body.language, "lines": lines}, ensure_ascii=False))
    db.commit()
    _enqueue_all(db, [child])
    audit("job.translated", job_id=str(child.id), source_job_id=str(parent.id), language=body.language)
    db.refresh(child)
    return _out(child)


@app.post("/v1/jobs/{job_id}/translations", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def translate_job(job_id: uuid.UUID, body: TranslationCreate, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Re-render a finished job with its captions in another language, as a new job. The speech does not change."""
    from video_studio.edits import CaptionEdit, EditRequest, apply_edits
    from video_studio.timeline import Timeline

    _require_storage()
    parent = _owned_job(db, tenant_id, job_id)
    _require_files(parent)
    if parent.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "only succeeded jobs can be translated")
    result = parent.result or {}
    if body.language == (result.get("caption_language") or result.get("language")):
        raise _unprocessable("language", "the captions are already in that language")
    src = job_dir(get_settings().data_dir, tenant_id, parent.id)
    if (src / "research.json").exists():
        # The fact-check covers the English words. A new translation has not been checked, so it must not carry
        # the parent's report and sources card.
        raise _unprocessable("language", "this video was fact-checked in its own language, so it cannot be translated")
    _admit_or_429(db, tenant_id)  # before the model call: a tenant at its limit costs nothing
    if parent.source_upload_id is not None:
        return _translate_upload_job(db, tenant_id, parent, body)
    tl = Timeline.model_validate_json((src / "timeline.json").read_text())
    source = [c.text for c in tl.captions()]
    if not source:
        raise HTTPException(status.HTTP_409_CONFLICT, "this video has no captions to translate")
    if len(source) > 500:
        raise HTTPException(status.HTTP_409_CONFLICT, "this video has too many captions to translate")
    durations = [max(1, c.duration_ms) for c in tl.captions()]
    lines = _translated_text(db, body, source, tenant_id=tenant_id, durations_ms=durations)
    edits = [CaptionEdit(index=i, text=line) for i, line in enumerate(lines)]
    return _derive_job(
        db,
        tenant_id,
        parent,
        apply_edits(tl, EditRequest(captions=edits)),
        "job.translated",
        options={"caption_language": body.language},
        language=body.language,
    )


EXPORT_PRESETS = {
    "vertical": (1080, 1920),
    "portrait": (1080, 1920),
    "portrait45": (1080, 1350),
    "square": (1080, 1080),
    "landscape": (1920, 1080),
}


class ExportRequest(BaseModel):
    preset: str = "vertical"
    fps: int = 30
    resolution: str = "1080p"
    include_gif: bool = False
    include_greenscreen_captions: bool = False
    chroma_hex: str = Field(default="#00FF00", pattern=r"^#[0-9A-Fa-f]{6}$")
    gif_width: int = Field(default=540, ge=64, le=1920)
    gif_fps: int = Field(default=15, ge=1, le=30)
    gif_max_duration_ms: int = Field(default=15_000, gt=0, le=60_000)

    @field_validator("preset")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in EXPORT_PRESETS:
            raise ValueError(f"unknown preset; choose one of {', '.join(EXPORT_PRESETS)}")
        return v

    @field_validator("fps", mode="before")
    @classmethod
    def _valid_fps(cls, v: object) -> int:
        if type(v) is not int or v not in (30, 60):
            raise ValueError("fps must be 30 or 60")
        return v

    @field_validator("resolution", mode="before")
    @classmethod
    def _valid_resolution(cls, v: object) -> str:
        from video_studio.quotas import normalize_resolution

        if not isinstance(v, str):
            raise ValueError("resolution must be one of 1080p, 1440p (2k), 2160p (4k)")
        return normalize_resolution(v)

    @field_validator("gif_width", mode="before")
    @classmethod
    def _valid_gif_width(cls, v: object) -> int:
        if type(v) is not int or not (64 <= v <= 1920) or v % 2 != 0:
            raise ValueError("gif_width must be an even integer within [64, 1920]")
        return v

    @field_validator("gif_fps", mode="before")
    @classmethod
    def _valid_gif_fps(cls, v: object) -> int:
        if type(v) is not int or not (1 <= v <= 30):
            raise ValueError("gif_fps must be an integer within [1, 30]")
        return v

    @field_validator("gif_max_duration_ms", mode="before")
    @classmethod
    def _valid_gif_max_duration(cls, v: object) -> int:
        if type(v) is not int or not (1 <= v <= 60_000):
            raise ValueError("gif_max_duration_ms must be an integer within [1, 60000]")
        return v


@app.get("/v1/exports/capabilities")
def export_capabilities(tenant_id: TenantId, db: DbSession) -> dict:
    """Return this tenant's plan-scoped export resolutions (1080p/1440p/2160p), fps, presets, and duration caps."""
    from video_studio.export_formats import export_capabilities_for_plan
    from video_studio.usage import plan_for

    tenant = db.get(Tenant, tenant_id)
    plan = plan_for(tenant)
    return export_capabilities_for_plan(plan)


@app.post("/v1/jobs/{job_id}/exports", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def export_job(job_id: uuid.UUID, body: ExportRequest, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Re-render a finished job at another aspect ratio, resolution (1080p/1440p/2160p), and/or fps."""
    from video_studio.export_formats import ExportOptions, ExportPlanRestrictionError, validate_export_for_plan
    from video_studio.usage import plan_for

    _require_storage()
    parent, tl = _finished_timeline(db, tenant_id, job_id)
    tenant = db.get(Tenant, tenant_id)
    plan = plan_for(tenant)
    try:
        export_opts = ExportOptions(
            preset=body.preset,  # type: ignore[arg-type]
            fps=body.fps,  # type: ignore[arg-type]
            resolution=body.resolution,  # type: ignore[arg-type]
            include_gif=body.include_gif,
            include_greenscreen_captions=body.include_greenscreen_captions,
            chroma_hex=body.chroma_hex,
            gif_width=body.gif_width,
            gif_fps=body.gif_fps,
            gif_max_duration_ms=body.gif_max_duration_ms,
        )
        width, height = validate_export_for_plan(export_opts, plan)
    except ExportPlanRestrictionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    exported = tl.model_copy(update={"width": width, "height": height, "fps": body.fps})
    job_options: dict[str, object] = {
        "export_preset": body.preset,
        "export_fps": body.fps,
        "export_resolution": export_opts.resolution,
    }
    if body.include_gif:
        job_options["include_gif"] = True
        job_options["gif_width"] = body.gif_width
        job_options["gif_fps"] = body.gif_fps
        job_options["gif_max_duration_ms"] = body.gif_max_duration_ms
    if body.include_greenscreen_captions:
        job_options["include_greenscreen_captions"] = True
        job_options["chroma_hex"] = body.chroma_hex
    return _derive_job(
        db,
        tenant_id,
        parent,
        exported,
        "job.exported",
        options=job_options,
        preset=body.preset,
        fps=body.fps,
        resolution=export_opts.resolution,
        include_gif=body.include_gif,
        include_greenscreen_captions=body.include_greenscreen_captions,
    )


class CheckoutRequest(BaseModel):
    plan: str
    interval: Literal["month", "year"] | None = None
    success_path: str | None = Field(default=None, max_length=200)
    cancel_path: str | None = Field(default=None, max_length=200)

    @field_validator("plan")
    @classmethod
    def _paid_plan(cls, v: str) -> str:
        from video_studio.billing import normalize_checkout_plan

        catalog_key, _internal, _iv = normalize_checkout_plan(v)
        return catalog_key

    @field_validator("success_path", "cancel_path")
    @classmethod
    def _relative_path(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not v.startswith("/") or v.startswith("//") or any(ch in v for ch in ("\r", "\n", "\\", " ")):
            raise ValueError("return path must be a relative path starting with /")
        return v


class PublicCheckoutRequest(BaseModel):
    plan: str = "pro"
    interval: Literal["month", "year"] | None = None
    success_path: str | None = Field(default=None, max_length=200)
    customer_email: str | None = Field(default=None, max_length=320)

    @field_validator("plan")
    @classmethod
    def _paid_plan(cls, v: str) -> str:
        from video_studio.billing import normalize_checkout_plan

        catalog_key, _internal, _iv = normalize_checkout_plan(v)
        return catalog_key

    @field_validator("success_path")
    @classmethod
    def _relative_path(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not v.startswith("/") or v.startswith("//") or any(ch in v for ch in ("\r", "\n", "\\", " ")):
            raise ValueError("return path must be a relative path starting with /")
        return v


class TopupCheckoutRequest(BaseModel):
    pack: str
    success_path: str | None = Field(default=None, max_length=200)
    cancel_path: str | None = Field(default=None, max_length=200)

    @field_validator("pack")
    @classmethod
    def _valid_pack(cls, v: str) -> str:
        from video_studio.billing import normalize_topup_pack

        norm = normalize_topup_pack(v)
        if norm is None:
            raise ValueError("pack must be one of topup_s, topup_m, or topup_l (aliases: s, m, l)")
        return norm

    @field_validator("success_path", "cancel_path")
    @classmethod
    def _relative_path(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not v.startswith("/") or v.startswith("//") or any(ch in v for ch in ("\r", "\n", "\\", " ")):
            raise ValueError("return path must be a relative path starting with /")
        return v


def _polar():
    from video_studio.billing import PolarClient, polar_api_base

    settings = get_settings()
    token = settings.polar_access_token.strip()
    if not token:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Polar billing is not configured")
    if settings.polar_env == "production" and settings.vs_env != "production":
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Polar production environment is not allowed outside production"
        )
    return PolarClient(token, base=polar_api_base(settings.polar_env))


def _polar_success_url(settings, success_path: str | None) -> str:
    """Build a Polar checkout success URL that always includes `{CHECKOUT_ID}` for /welcome verification."""
    if success_path:
        base = f"{settings.web_origin}{success_path}"
        if "{CHECKOUT_ID}" in base:
            return base
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}checkout_id={{CHECKOUT_ID}}"
    return f"{settings.web_origin}/welcome?checkout_id={{CHECKOUT_ID}}"


def _stripe():
    from video_studio.billing import StripeClient, stripe_key_is_live

    settings = get_settings()
    key = settings.stripe_secret_key
    if not key:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing is not configured")
    if stripe_key_is_live(key) is True and settings.vs_env != "production":
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "live Stripe key is not allowed outside production")
    return StripeClient(key)


def _customer_id(db: Session, tenant: Tenant, stripe) -> str:
    if not tenant.stripe_customer_id:
        tenant.stripe_customer_id = stripe.create_customer(str(tenant.id), tenant.name, f"customer-{tenant.id}")
        db.commit()
    return tenant.stripe_customer_id


@app.get("/v1/billing/plans")
def billing_plans(
    kind: Literal["subscription", "topup", "license"] | None = None,
    interval: Literal["month", "year", "one_time"] | None = None,
) -> list[dict]:
    """Configured plans, top-up packs, and self-hosted license with live cached Polar prices (never hard-coded)."""
    from video_studio.billing import billing_plans_catalog

    s = get_settings()
    polar_client = None
    if s.payments_provider == "polar" and s.polar_access_token.strip():
        try:
            polar_client = _polar()
        except HTTPException:
            polar_client = None
    return billing_plans_catalog(s, polar_client=polar_client, kind=kind, interval=interval)


@app.get("/v1/billing/usage")
def billing_usage(
    tenant_id: TenantId,
    db: DbSession,
    month: Annotated[str | None, Query(description="YYYY-MM, UTC; default this month")] = None,
    ledger_limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    """Caller's billing usage: render minutes, AI credits, active top-up balances, and recent credit ledger."""
    from video_studio.billing import tenant_billing_usage

    try:
        return tenant_billing_usage(db, get_settings(), tenant_id, month=month, ledger_limit=ledger_limit)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "month must look like 2026-12") from exc


@app.get("/v1/billing/status")
def billing_status(tenant_id: TenantId, db: DbSession) -> dict:
    """Caller's billing status, plan, limits and usage (always accessible while authenticated, even when unpaid)."""
    from video_studio.billing import active_credit_balance
    from video_studio.quotas import allowed_resolutions_for_plan, next_period_start
    from video_studio.usage import current_usage, plan_for

    now_ts = utcnow()
    tenant = db.get(Tenant, tenant_id)
    plan, usage = plan_for(tenant), current_usage(db, tenant, now_ts)
    topup = active_credit_balance(db, tenant.id, now=now_ts)
    s = get_settings()
    pricing_url = f"{s.web_origin}/pricing"
    return {
        "tenant_id": str(tenant.id),
        "name": tenant.name,
        "plan": plan.name,
        "provider": s.payments_provider,
        "polar_env": s.polar_env if s.payments_provider == "polar" else None,
        "status": tenant.billing_status,
        "billing_status": tenant.billing_status,
        "active": tenant.billing_status == "active",
        "has_billing_account": bool(tenant.polar_customer_id or tenant.stripe_customer_id),
        "pricing_url": pricing_url,
        "upgrade_url": pricing_url,
        "topup_credits_balance": topup["credits"],
        "bonus_render_seconds": topup["bonus_render_seconds"],
        "limits": {
            "monthly_render_seconds": plan.monthly_render_seconds,
            "max_concurrent_jobs": plan.max_concurrent_jobs,
            "max_video_seconds": plan.max_video_seconds,
            "max_upload_bytes": plan.max_upload_bytes,
            "max_upload_seconds": plan.max_upload_seconds,
            "max_upload_storage_bytes": plan.max_upload_storage_bytes,
            "max_export_resolution": plan.max_export_resolution,
            "allowed_export_resolutions": list(allowed_resolutions_for_plan(plan)),
        },
        "usage": {
            "period_start": usage.period_start.isoformat(),
            "period_end": next_period_start(usage.period_start, tenant.created_at.day).isoformat(),
            "render_seconds_used": usage.render_seconds_used,
            "jobs_running": usage.jobs_running,
        },
    }


@app.post("/v1/billing/public-checkout")
def billing_public_checkout(body: PublicCheckoutRequest, request: Request) -> dict:
    """Start a Polar hosted checkout without requiring an account form beforehand (IP rate-limited)."""
    from video_studio.auth import normalize_email
    from video_studio.auth_api import _enforce_auth_rate_limit
    from video_studio.billing import BillingError, normalize_checkout_plan, parse_polar_product_ids

    _enforce_auth_rate_limit(request, "public_checkout")
    s = get_settings()
    if s.payments_provider != "polar":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "public checkout requires VS_PAYMENTS_PROVIDER=polar; sign in first for Stripe checkout",
        )
    try:
        catalog_key, internal_plan, resolved_interval = normalize_checkout_plan(body.plan, interval=body.interval)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    polar = _polar()
    products = parse_polar_product_ids(s.polar_product_ids)
    product_id = products.get(catalog_key)
    if not product_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"Polar product ID for plan {catalog_key!r} is not configured"
        )
    customer_email: str | None = None
    if body.customer_email:
        try:
            customer_email = normalize_email(body.customer_email)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    success_url = _polar_success_url(s, body.success_path)
    return_url = f"{s.web_origin}/pricing"
    try:
        checkout = polar.create_checkout(
            product_id,
            success_url,
            customer_email=customer_email,
            metadata={"plan": internal_plan, "catalog_key": catalog_key, "interval": resolved_interval},
            return_url=return_url,
        )
    except BillingError as exc:
        log.warning("polar public checkout refused (HTTP %s): %s", exc.status, exc)
        raise HTTPException(exc.status, BILLING_REFUSED) from exc
    url = checkout.get("url")
    if not isinstance(url, str) or not url:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, BILLING_REFUSED)
    audit("billing.public_checkout_started", provider="polar", plan=catalog_key)
    return {"url": url, "checkout_id": checkout.get("id"), "provider": "polar", "plan": catalog_key}


@app.post("/v1/billing/checkout")
def billing_checkout(body: CheckoutRequest, tenant_id: TenantId, request: Request, db: DbSession) -> dict:
    from video_studio.billing import (
        BillingError,
        normalize_checkout_plan,
        parse_polar_product_ids,
        resolve_plan_price_id,
    )
    from video_studio.db import User

    _require_owner_role(request)
    try:
        catalog_key, internal_plan, resolved_interval = normalize_checkout_plan(body.plan, interval=body.interval)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    tenant = db.get(Tenant, tenant_id)
    s = get_settings()
    if s.payments_provider == "polar":
        polar = _polar()
        products = parse_polar_product_ids(s.polar_product_ids)
        product_id = products.get(catalog_key)
        if not product_id:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, f"Polar product ID for plan {catalog_key!r} is not configured"
            )
        owner = db.execute(select(User).where(User.tenant_id == tenant_id).limit(1)).scalar_one_or_none()
        success_url = _polar_success_url(s, body.success_path)
        return_url = f"{s.web_origin}{body.cancel_path}" if body.cancel_path else f"{s.web_origin}/pricing"
        try:
            checkout = polar.create_checkout(
                product_id,
                success_url,
                customer_email=owner.email if owner is not None else None,
                metadata={
                    "tenant_id": str(tenant_id),
                    "plan": internal_plan,
                    "catalog_key": catalog_key,
                    "interval": resolved_interval,
                },
                external_customer_id=str(tenant_id),
                return_url=return_url,
            )
        except BillingError as exc:
            log.warning("polar checkout refused (HTTP %s): %s", exc.status, exc)
            raise HTTPException(exc.status, BILLING_REFUSED) from exc
        url = checkout.get("url")
        if not isinstance(url, str) or not url:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, BILLING_REFUSED)
        audit("billing.checkout_started", provider="polar", plan=catalog_key)
        return {"url": url, "checkout_id": checkout.get("id"), "provider": "polar", "plan": catalog_key}

    stripe = _stripe()
    success_url = f"{s.web_origin}{body.success_path}" if body.success_path else s.billing_success_url
    cancel_url = f"{s.web_origin}{body.cancel_path}" if body.cancel_path else s.billing_cancel_url
    try:
        customer = _customer_id(db, tenant, stripe)
        price_id = resolve_plan_price_id(stripe, catalog_key, s, interval=resolved_interval)
        url = stripe.create_checkout_session(
            customer,
            price_id,
            success_url,
            cancel_url,
            str(tenant_id),
            f"checkout-{tenant_id}-{catalog_key}-{uuid.uuid4().hex[:8]}",
            plan=internal_plan,
        )
    except BillingError as exc:
        log.warning("billing checkout refused (HTTP %s): %s", exc.status, exc)  # Stripe's text can repeat the name sent
        raise HTTPException(exc.status, BILLING_REFUSED) from exc
    audit("billing.checkout_started", provider="stripe", plan=catalog_key)
    return {"url": url}


@app.post("/v1/billing/topup")
def billing_topup(body: TopupCheckoutRequest, tenant_id: TenantId, request: Request, db: DbSession) -> dict:
    """Create a one-time Polar hosted checkout session for a credit top-up pack (topup_s, topup_m, topup_l)."""
    from video_studio.billing import TOPUP_PACKS, BillingError, parse_polar_product_ids
    from video_studio.db import User

    _require_owner_role(request)
    pack = TOPUP_PACKS[body.pack]
    s = get_settings()
    if s.payments_provider != "polar":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "credit top-up checkout requires VS_PAYMENTS_PROVIDER=polar",
        )
    polar = _polar()
    products = parse_polar_product_ids(s.polar_product_ids)
    product_id = products.get(pack.id)
    if not product_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Polar product ID for top-up pack {pack.id!r} is not configured",
        )
    owner = db.execute(select(User).where(User.tenant_id == tenant_id).limit(1)).scalar_one_or_none()
    success_url = _polar_success_url(s, body.success_path)
    return_url = f"{s.web_origin}{body.cancel_path}" if body.cancel_path else f"{s.web_origin}/pricing#topups"
    try:
        checkout = polar.create_checkout(
            product_id,
            success_url,
            customer_email=owner.email if owner is not None else None,
            metadata={
                "tenant_id": str(tenant_id),
                "pack_id": pack.id,
                "catalog_key": pack.id,
                "kind": "topup",
            },
            external_customer_id=str(tenant_id),
            return_url=return_url,
        )
    except BillingError as exc:
        log.warning("polar topup checkout refused (HTTP %s): %s", exc.status, exc)
        raise HTTPException(exc.status, BILLING_REFUSED) from exc
    url = checkout.get("url")
    if not isinstance(url, str) or not url:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, BILLING_REFUSED)
    audit("billing.topup_checkout_started", provider="polar", pack=pack.id)
    return {
        "url": url,
        "checkout_id": checkout.get("id"),
        "provider": "polar",
        "pack": pack.id,
        "credits": pack.credits,
        "ai_allowance_usd": pack.ai_allowance_usd,
        "bonus_render_seconds": pack.bonus_render_seconds,
    }


@app.post("/v1/billing/portal")
def billing_portal(tenant_id: TenantId, request: Request, db: DbSession) -> dict:
    from video_studio.billing import BillingError

    _require_owner_role(request)

    s = get_settings()
    tenant = db.get(Tenant, tenant_id)
    use_polar = s.payments_provider == "polar" or (
        bool(tenant.polar_customer_id) and not bool(tenant.stripe_customer_id)
    )
    if use_polar:
        polar = _polar()
        if not tenant.polar_customer_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "no billing account yet; start a checkout first")
        try:
            url = polar.create_customer_portal_session(
                tenant.polar_customer_id,
                return_url=f"{s.web_origin}/pricing",
            )
            return {"url": url, "provider": "polar"}
        except BillingError as exc:
            log.warning("polar portal refused (HTTP %s): %s", exc.status, exc)
            raise HTTPException(exc.status, BILLING_REFUSED) from exc

    stripe = _stripe()
    if not tenant.stripe_customer_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "no billing account yet; start a checkout first")
    try:
        return {"url": stripe.create_portal_session(tenant.stripe_customer_id, s.billing_success_url)}
    except BillingError as exc:
        log.warning("billing portal refused (HTTP %s): %s", exc.status, exc)
        raise HTTPException(exc.status, BILLING_REFUSED) from exc


def _apply_stripe_event(event: dict) -> dict:
    """Apply one verified Stripe event once, and never let an older, foreign, or cancelled subscription win.

    Handles `checkout.session.completed`, `customer.subscription.created/updated/deleted`, and
    `invoice.payment_failed`. The event id insert and tenant update share one transaction so retries are
    strictly idempotent.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from video_studio.billing import (
        billing_status_from_subscription_event,
        checkout_session_from_event,
        invoice_payment_failed_from_event,
        is_terminal_subscription_event,
        plan_change_from_event,
        subscription_created,
        subscription_customer,
        subscription_ref,
    )
    from video_studio.db import StripeEvent, StripeSubscription, session_scope

    skipped = {"received": True, "applied": False}
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id:
        return skipped
    event_type = event.get("type")
    settings = get_settings()

    with session_scope() as db:
        first = db.execute(
            pg_insert(StripeEvent)
            .values(id=event_id, received_at=utcnow())
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(StripeEvent.id)
        ).scalar_one_or_none()
        if first is None:
            return skipped

        if event_type == "checkout.session.completed":
            info = checkout_session_from_event(event)
            if not info or not info["customer"]:
                return skipped
            tenant = None
            if info["tenant_id"]:
                try:
                    tid = uuid.UUID(info["tenant_id"])
                except ValueError:
                    return skipped
                tenant = db.execute(select(Tenant).where(Tenant.id == tid).with_for_update()).scalar_one_or_none()
            else:
                tenant = db.execute(
                    select(Tenant).where(Tenant.stripe_customer_id == info["customer"]).with_for_update()
                ).scalar_one_or_none()
            if tenant is None or tenant.stripe_customer_id != info["customer"]:
                return skipped
            raw_created = event.get("created")
            event_created = raw_created if isinstance(raw_created, int) and not isinstance(raw_created, bool) else None
            chk_sub_id = info["subscription"]
            if chk_sub_id:
                sub_row = db.get(StripeSubscription, (tenant.id, chk_sub_id))
                if sub_row is not None and (
                    sub_row.terminal or (event_created is not None and event_created < sub_row.last_event_created)
                ):
                    return skipped
            elif tenant.stripe_subscription_id:
                cur_sub = db.get(StripeSubscription, (tenant.id, tenant.stripe_subscription_id))
                if cur_sub is not None and cur_sub.terminal:
                    return skipped
            tenant.billing_status = "active"
            if info["plan"] and tenant.plan == "free":
                tenant.plan = info["plan"]
            activated_plan = tenant.plan
            activated_tid = str(tenant.id)
            audit("billing.checkout_completed", tenant=activated_tid, plan=activated_plan)
            return {"received": True, "applied": True, "status": "active", "plan": activated_plan}

        if event_type == "invoice.payment_failed":
            info = invoice_payment_failed_from_event(event)
            if not info or not info["customer"]:
                return skipped
            tenant = None
            if info["tenant_id"]:
                try:
                    tid = uuid.UUID(info["tenant_id"])
                except ValueError:
                    return skipped
                tenant = db.execute(select(Tenant).where(Tenant.id == tid).with_for_update()).scalar_one_or_none()
            else:
                tenant = db.execute(
                    select(Tenant).where(Tenant.stripe_customer_id == info["customer"]).with_for_update()
                ).scalar_one_or_none()
            if tenant is None or tenant.stripe_customer_id != info["customer"]:
                return skipped
            if (
                info["subscription"]
                and tenant.stripe_subscription_id
                and tenant.stripe_subscription_id != info["subscription"]
            ):
                return skipped
            tenant.billing_status = "past_due"
            failed_plan = tenant.plan
            failed_tid = str(tenant.id)
            audit("billing.payment_failed", tenant=failed_tid, plan=failed_plan)
            return {"received": True, "applied": True, "status": "past_due", "plan": failed_plan}

        change = plan_change_from_event(event, settings=settings)
        new_billing_status = billing_status_from_subscription_event(event)
        terminal = is_terminal_subscription_event(event)
        sub_id, created = subscription_ref(event)
        sub_created = subscription_created(event)
        customer = subscription_customer(event)

        # `past_due` subscription updates keep the tenant's plan (per plan_change_from_event)
        # while transitioning billing_status to `past_due` so entitlement blocks until paid.
        if change is None and new_billing_status == "past_due":
            meta_tid = (event.get("data") or {}).get("object", {}).get("metadata") or {}
            raw_tid = meta_tid.get("tenant_id") if isinstance(meta_tid, dict) else None
            if not isinstance(raw_tid, str) or not raw_tid or sub_id is None or created is None or customer is None:
                return skipped
            try:
                tenant_uuid = uuid.UUID(raw_tid)
            except ValueError:
                return skipped
            tenant = db.execute(select(Tenant).where(Tenant.id == tenant_uuid).with_for_update()).scalar_one_or_none()
            if tenant is None or tenant.stripe_customer_id != customer:
                return skipped
            sub_row = db.get(StripeSubscription, (tenant.id, sub_id))
            if sub_row is not None and (sub_row.terminal or created < sub_row.last_event_created):
                return skipped
            if tenant.stripe_subscription_id is not None and tenant.stripe_subscription_id != sub_id:
                return skipped
            if sub_row is None:
                db.add(
                    StripeSubscription(
                        tenant_id=tenant.id,
                        id=sub_id,
                        last_event_created=created,
                        terminal=False,
                    )
                )
            else:
                sub_row.last_event_created = max(sub_row.last_event_created, created)
            tenant.billing_status = "past_due"
            pd_plan = tenant.plan
            audit("billing.status_changed", tenant=str(tenant_uuid), status="past_due", stripe_event=event_type)
            return {"received": True, "applied": True, "status": "past_due", "plan": pd_plan}

        if (
            not (change and isinstance(change[0], str) and change[0] and change[1])
            or sub_id is None
            or sub_created is None
            or created is None
        ):
            return skipped
        try:
            tenant_uuid = uuid.UUID(change[0])
        except ValueError:
            return skipped
        tenant = db.execute(select(Tenant).where(Tenant.id == tenant_uuid).with_for_update()).scalar_one_or_none()
        if tenant is None:
            return skipped
        if customer is None or tenant.stripe_customer_id != customer:
            return skipped
        plan = change[1]
        current = tenant.stripe_subscription_id
        sub_row = db.get(StripeSubscription, (tenant.id, sub_id))
        if sub_row is not None and sub_row.terminal:
            return skipped
        if (sub_row is not None or current == sub_id) and event_type == "customer.subscription.created":
            return skipped
        if sub_row is not None and created < sub_row.last_event_created:
            return skipped
        if current == sub_id and tenant.plan_event_created is not None and created < tenant.plan_event_created:
            return skipped

        def _record_sub() -> None:
            if sub_row is None:
                db.add(
                    StripeSubscription(
                        tenant_id=tenant.id,
                        id=sub_id,
                        last_event_created=created,
                        terminal=terminal,
                    )
                )
            else:
                sub_row.last_event_created = max(sub_row.last_event_created, created)
                sub_row.terminal = sub_row.terminal or terminal

        if current is not None and current != sub_id:
            if plan == "free":
                # Record cancellation/unpaid state on that foreign subscription so its late `created` cannot
                # resurrect later, without disturbing the subscription that actually owns the tenant.
                _record_sub()
                return skipped
            if tenant.stripe_subscription_created is None:
                return skipped
            newer = (
                sub_created >= tenant.stripe_subscription_created
                if tenant.plan == "free"
                else sub_created > tenant.stripe_subscription_created
            )
            if not newer:
                return skipped

        _record_sub()
        previous_plan = tenant.plan
        if current is None and plan == "free":
            # A subscription that never activated must not claim stripe_subscription_id or block an earlier
            # 3DS/async checkout that is still completing.
            tenant.plan = "free"
            if new_billing_status and tenant.billing_status != "active":
                tenant.billing_status = new_billing_status
        else:
            tenant.stripe_subscription_id = sub_id
            tenant.stripe_subscription_created = sub_created
            tenant.plan = plan
            tenant.plan_event_created = created
            if new_billing_status:
                tenant.billing_status = new_billing_status
        plan_changed = previous_plan != tenant.plan
    if plan_changed:
        audit("billing.plan_changed", tenant=str(tenant_uuid), plan=plan, stripe_event=event_type)
    return {"received": True, "applied": True, "plan": plan}


@app.post("/v1/billing/webhook")
async def billing_webhook(request: Request) -> dict:
    """Stripe webhook: signature-verified; switches the tenant's plan on subscription changes."""
    from fastapi.concurrency import run_in_threadpool

    from video_studio.billing import BillingError, stripe_key_is_live, verify_webhook

    settings = get_settings()
    secret = settings.stripe_webhook_secret
    if not secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing is not configured")
    payload = await request.body()
    try:
        event = verify_webhook(payload, request.headers.get("stripe-signature", ""), secret)
    except BillingError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not isinstance(event, dict):
        return {"received": True, "applied": False}
    expected_live = stripe_key_is_live(settings.stripe_secret_key)
    livemode = event.get("livemode")
    if expected_live is not None:
        if not isinstance(livemode, bool) or livemode != expected_live:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "webhook livemode does not match configured Stripe key mode"
            )
    elif livemode is True and settings.vs_env != "production":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "live Stripe webhooks are refused outside production")
    return await run_in_threadpool(_apply_stripe_event, event)


def _apply_polar_event(event: dict, webhook_id: str) -> dict:
    """Apply one verified Polar webhook event atomically and idempotently.

    Handles `order.paid`, `subscription.created|updated|active|canceled|revoked`, and
    `order.refunded` / `refund.created`. Deduplicates by `(provider='polar', event_id)`
    in `billing_webhook_events` and raises HTTP 404 on explicit cross-tenant mismatch.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from video_studio.auth import provision_polar_account
    from video_studio.billing import extract_polar_event_info
    from video_studio.db import BillingWebhookEvent, PolarSubscription, User, session_scope

    settings = get_settings()
    info = extract_polar_event_info(event, settings=settings)
    event_type = info["type"]
    if not webhook_id or not event_type:
        return {"received": True, "applied": False}

    with session_scope() as db:
        first = db.execute(
            pg_insert(BillingWebhookEvent)
            .values(provider="polar", event_id=webhook_id, event_type=event_type, received_at=utcnow())
            .on_conflict_do_nothing(index_elements=["provider", "event_id"])
            .returning(BillingWebhookEvent.event_id)
        ).scalar_one_or_none()
        if first is None:
            return {"received": True, "applied": False, "replayed": True}

        def _resolve_existing_tenant() -> Tenant | None:
            if info["tenant_id"]:
                try:
                    tid = uuid.UUID(info["tenant_id"])
                except ValueError as exc:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found") from exc
                t = db.execute(select(Tenant).where(Tenant.id == tid).with_for_update()).scalar_one_or_none()
                if t is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
                if info["customer_id"] and t.polar_customer_id and t.polar_customer_id != info["customer_id"]:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
                return t
            if info["customer_id"]:
                t = db.execute(
                    select(Tenant).where(Tenant.polar_customer_id == info["customer_id"]).with_for_update()
                ).scalar_one_or_none()
                if t is not None:
                    return t
            if info["customer_email"]:
                u = db.execute(select(User).where(User.email == info["customer_email"])).scalar_one_or_none()
                if u is not None:
                    return db.execute(
                        select(Tenant).where(Tenant.id == u.tenant_id).with_for_update()
                    ).scalar_one_or_none()
            return None

        if event_type == "order.paid":
            if info.get("kind") == "topup" and info.get("pack_id"):
                from video_studio.billing import record_credit_topup_grant

                tenant = _resolve_existing_tenant()
                if tenant is None:
                    return {"received": True, "applied": False}
                if info["customer_id"] and not tenant.polar_customer_id:
                    tenant.polar_customer_id = info["customer_id"]
                order_key = info.get("order_id") or webhook_id
                entry, created = record_credit_topup_grant(
                    db,
                    tenant_id=tenant.id,
                    provider="polar",
                    external_order_id=order_key,
                    pack_id=info["pack_id"],
                    product_id=info["product_id"],
                    webhook_event_id=webhook_id,
                    meta={"event_type": event_type, "customer_id": info["customer_id"]},
                )
                if not created or entry is None:
                    return {
                        "received": True,
                        "applied": False,
                        "replayed": True,
                        "kind": "topup",
                        "pack": info["pack_id"],
                        "order_id": order_key,
                    }
                applied_tid, applied_plan = str(tenant.id), tenant.plan
                audit(
                    "billing.polar_topup_credited",
                    tenant=applied_tid,
                    pack=entry.pack_id,
                    order_id=order_key,
                    credits=entry.credits_delta,
                )
                return {
                    "received": True,
                    "applied": True,
                    "kind": "topup",
                    "pack": entry.pack_id,
                    "order_id": order_key,
                    "credits_granted": entry.credits_delta,
                    "bonus_render_seconds": entry.bonus_render_seconds,
                    "plan": applied_plan,
                }
            try:
                tenant, _ = provision_polar_account(
                    db,
                    email=info["customer_email"],
                    name=info["customer_name"],
                    plan=info["plan"],
                    polar_customer_id=info["customer_id"],
                    polar_subscription_id=info["subscription_id"],
                    tenant_id_hint=info["tenant_id"],
                    activate=True,
                )
            except LookupError as exc:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found") from exc
            if info["subscription_id"]:
                sub_row = db.get(PolarSubscription, (tenant.id, info["subscription_id"]))
                if sub_row is None:
                    db.add(
                        PolarSubscription(
                            tenant_id=tenant.id,
                            id=info["subscription_id"],
                            last_event_at=info["event_ts"],
                            terminal=False,
                        )
                    )
                elif not sub_row.terminal:
                    sub_row.last_event_at = max(sub_row.last_event_at, info["event_ts"])
            applied_tid, applied_plan = str(tenant.id), tenant.plan
            audit("billing.polar_order_paid", tenant=applied_tid, plan=applied_plan)
            return {"received": True, "applied": True, "status": "active", "plan": applied_plan}

        if event_type in ("order.refunded", "refund.created"):
            tenant = _resolve_existing_tenant()
            if tenant is None:
                return {"received": True, "applied": False}
            if not info["refund_full"]:
                return {"received": True, "applied": False}
            if info.get("order_id"):
                from video_studio.billing import record_credit_topup_refund

                clawback, clawed = record_credit_topup_refund(
                    db,
                    tenant_id=tenant.id,
                    provider="polar",
                    external_order_id=info["order_id"],
                    webhook_event_id=webhook_id,
                    meta={"event_type": event_type},
                )
                if clawback is not None:
                    refunded_tid = str(tenant.id)
                    if clawed:
                        audit(
                            "billing.polar_topup_refunded",
                            tenant=refunded_tid,
                            order_id=info["order_id"],
                            credits_delta=clawback.credits_delta,
                        )
                    return {
                        "received": True,
                        "applied": clawed,
                        "replayed": not clawed,
                        "kind": "topup_refund",
                        "order_id": info["order_id"],
                        "credits_delta": clawback.credits_delta,
                        "plan": tenant.plan,
                    }
            tenant.billing_status = "cancelled"
            tenant.plan = "free"
            if tenant.polar_subscription_id:
                sub_row = db.get(PolarSubscription, (tenant.id, tenant.polar_subscription_id))
                if sub_row is not None:
                    sub_row.terminal = True
                    sub_row.last_event_at = max(sub_row.last_event_at, info["event_ts"])
            refunded_tid = str(tenant.id)
            audit("billing.polar_refunded", tenant=refunded_tid, event_type=event_type)
            return {"received": True, "applied": True, "status": "cancelled", "plan": "free"}

        if event_type in (
            "subscription.created",
            "subscription.updated",
            "subscription.active",
            "subscription.canceled",
            "subscription.revoked",
        ):
            polar_status = info["status"]
            if event_type == "subscription.active":
                polar_status = "active"
            elif event_type in ("subscription.canceled", "subscription.revoked"):
                polar_status = "canceled"

            is_active = polar_status in ("active", "trialing")
            is_terminal = polar_status in ("canceled", "revoked", "incomplete_expired")
            is_past_due = polar_status in ("past_due", "unpaid", "incomplete")

            if is_active:
                try:
                    tenant, _ = provision_polar_account(
                        db,
                        email=info["customer_email"],
                        name=info["customer_name"],
                        plan=info["plan"],
                        polar_customer_id=info["customer_id"],
                        polar_subscription_id=info["subscription_id"],
                        tenant_id_hint=info["tenant_id"],
                        activate=False,
                    )
                except LookupError as exc:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found") from exc
            else:
                tenant = _resolve_existing_tenant()
                if tenant is None:
                    return {"received": True, "applied": False}

            sub_id = info["subscription_id"]
            if sub_id:
                sub_row = db.get(PolarSubscription, (tenant.id, sub_id))
                if sub_row is not None:
                    if sub_row.terminal and not is_terminal:
                        return {"received": True, "applied": False}
                    if info["event_ts"] < sub_row.last_event_at:
                        return {"received": True, "applied": False}
                    sub_row.last_event_at = max(sub_row.last_event_at, info["event_ts"])
                    sub_row.terminal = sub_row.terminal or is_terminal
                else:
                    db.add(
                        PolarSubscription(
                            tenant_id=tenant.id,
                            id=sub_id,
                            last_event_at=info["event_ts"],
                            terminal=is_terminal,
                        )
                    )

            if is_active:
                tenant.billing_status = "active"
                if info["plan"]:
                    tenant.plan = info["plan"]
                if info["customer_id"] and not tenant.polar_customer_id:
                    tenant.polar_customer_id = info["customer_id"]
                if sub_id:
                    tenant.polar_subscription_id = sub_id
            elif is_past_due:
                tenant.billing_status = "past_due"
                if polar_status == "unpaid":
                    tenant.plan = "free"
            elif is_terminal:
                tenant.billing_status = "cancelled"
                tenant.plan = "free"
            else:
                return {"received": True, "applied": False}

            out_status, out_plan, out_tid = tenant.billing_status, tenant.plan, str(tenant.id)
            audit("billing.polar_subscription", tenant=out_tid, event_type=event_type, status=out_status, plan=out_plan)
            return {"received": True, "applied": True, "status": out_status, "plan": out_plan}

        return {"received": True, "applied": False}


@app.post("/v1/billing/polar/webhook")
async def billing_polar_webhook(request: Request) -> dict:
    """Polar Standard Webhooks receiver: verifies HMAC-SHA256 signature and updates tenant entitlements."""
    from fastapi.concurrency import run_in_threadpool

    from video_studio.billing import BillingError, verify_polar_webhook

    settings = get_settings()
    secret = settings.polar_webhook_secret.strip()
    if not secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Polar webhook is not configured")
    payload = await request.body()
    webhook_id = request.headers.get("webhook-id", "")
    webhook_ts = request.headers.get("webhook-timestamp", "")
    webhook_sig = request.headers.get("webhook-signature", "")
    try:
        event = verify_polar_webhook(payload, webhook_id, webhook_ts, webhook_sig, secret)
    except BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return await run_in_threadpool(_apply_polar_event, event, webhook_id.strip())


class ExperimentCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    templates: list[str] = Field(min_length=2, max_length=4)


class ObservationIn(BaseModel):
    variant: str = Field(pattern="^[A-D]$")
    impressions: int = Field(ge=0)
    views: int = Field(ge=0)
    watch_seconds: float = Field(ge=0)
    likes: int = Field(ge=0)


def _experiment_out(db: Session, exp) -> dict:
    from video_studio.db import ExperimentObservation, ExperimentVariant
    from video_studio.experiments import Observation, Variant, summarize
    from video_studio.post_analytics import experiment_synced_data

    rows = (
        db.execute(
            select(ExperimentVariant).where(ExperimentVariant.experiment_id == exp.id).order_by(ExperimentVariant.key)
        )
        .scalars()
        .all()
    )
    obs = db.execute(select(ExperimentObservation).where(ExperimentObservation.experiment_id == exp.id)).scalars()
    manual_observations = [Observation(o.variant, o.impressions, o.views, o.watch_seconds, o.likes) for o in obs]
    synced = experiment_synced_data(db, exp.tenant_id, exp.id, list(rows))
    observations = [*manual_observations, *synced["auto_observations"]]
    jobs = {j.id: j for j in db.execute(select(Job).where(Job.id.in_([r.job_id for r in rows]))).scalars()}
    return {
        "id": str(exp.id),
        "topic": exp.topic,
        "created_at": exp.created_at.isoformat(),
        "variants": [
            {"key": r.key, "template": r.template, "job_id": str(r.job_id), "status": jobs[r.job_id].status.value}
            for r in rows
        ],
        "results": summarize([Variant(r.key, r.template) for r in rows], observations),
        "manual_observation_count": len(manual_observations),
        "auto_sync_observation_count": len(synced["auto_observations"]),
        "clamped_anomalies_count": synced["clamped_anomalies_count"],
        "synced_post_totals": synced["synced_post_totals"],
        "publications": synced["publications"],
    }


def _owned_experiment(db: Session, tenant_id: uuid.UUID, experiment_id: uuid.UUID):
    from video_studio.db import Experiment

    exp = db.execute(
        select(Experiment).where(Experiment.id == experiment_id, Experiment.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if exp is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "experiment not found")
    return exp


@app.post("/v1/experiments", status_code=status.HTTP_202_ACCEPTED)
def create_experiment(body: ExperimentCreate, tenant_id: TenantId, db: DbSession) -> dict:
    """Render one topic with 2-4 templates (variants A-D) to compare their performance."""
    from video_studio.db import Experiment, ExperimentVariant
    from video_studio.experiments import plan_variants
    from video_studio.templates import TEMPLATES
    from video_studio.usage import bulk_rejection, current_usage, plan_for

    _require_storage()
    try:
        variants = plan_variants(body.templates, TEMPLATES)
    except ValueError as exc:
        raise _unprocessable("templates", str(exc)) from exc
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    usage = current_usage(db, tenant, utcnow(), include_reserved=True)
    if reason := bulk_rejection(plan_for(tenant), usage, len(variants)):
        db.rollback()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, reason)
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, get_settings(), tenant_id, operation="experiments.create", rollback_on_deny=True)
    topic = " ".join(body.topic.split())
    exp = Experiment(tenant_id=tenant_id, topic=topic)
    db.add(exp)
    db.flush()
    jobs = []
    for v in variants:
        job = Job(tenant_id=tenant_id, topic=topic, template=v.template)
        db.add(job)
        db.flush()
        db.add(ExperimentVariant(experiment_id=exp.id, key=v.key, template=v.template, job_id=job.id))
        jobs.append(job)
    db.commit()
    _enqueue_all(db, jobs)
    audit("experiment.created", experiment_id=str(exp.id), variants=len(jobs))
    return _experiment_out(db, exp)


@app.post("/v1/experiments/{experiment_id}/observations", status_code=status.HTTP_201_CREATED)
def record_observation(experiment_id: uuid.UUID, body: ObservationIn, tenant_id: TenantId, db: DbSession) -> dict:
    """Record performance numbers for one variant (e.g. copied from platform analytics)."""
    from video_studio.db import ExperimentObservation, ExperimentVariant

    exp = _owned_experiment(db, tenant_id, experiment_id)
    known = set(db.scalars(select(ExperimentVariant.key).where(ExperimentVariant.experiment_id == exp.id)))
    if body.variant not in known:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown variant for this experiment")
    if body.views > body.impressions:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "views cannot exceed impressions")
    db.add(ExperimentObservation(experiment_id=exp.id, **body.model_dump()))
    db.commit()
    return _experiment_out(db, exp)


@app.get("/v1/experiments/{experiment_id}")
def get_experiment(experiment_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    return _experiment_out(db, _owned_experiment(db, tenant_id, experiment_id))


@app.get("/v1/recommendations")
def get_recommendation(
    tenant_id: TenantId, db: DbSession, half_life_days: Annotated[float, Query(gt=0, le=365)] = 30.0
) -> dict:
    """Recommend a default template from this tenant's significant A/B experiments."""
    return _recommendation(db, tenant_id, half_life_days)


def _enqueue_all(db: Session, jobs: list[Job]) -> None:
    """Enqueue committed jobs; if the broker fails, fail the jobs not yet enqueued and answer 503."""
    from video_studio.worker import enqueue

    for i, job in enumerate(jobs):
        try:
            enqueue(job.id)
        except Exception as exc:
            log.exception("enqueue failed for job %s", job.id)
            now = utcnow()
            for stranded in jobs[i:]:
                stranded.status, stranded.error, stranded.finished_at = JobStatus.FAILED, "could not enqueue job", now
            db.commit()
            from video_studio.job_events import publish_job_event

            for stranded in jobs[i:]:
                publish_job_event(stranded.id, "job.failed", status="failed", error=stranded.error)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc


def _resolve_template(db: Session, tenant_id: uuid.UUID, template: str) -> str:
    return _recommendation(db, tenant_id)["template"] if template == AUTO_TEMPLATE else template


def _resolve_template_obj(db: Session, tenant_id: uuid.UUID, template: str):
    """Resolve `template` (built-in, 'auto', or tenant custom template) to `(template_id, Template)`.

    Raises 404 when `template` belongs to another tenant, and 422 when unknown everywhere.
    """
    from video_studio.custom_presets import CustomPresetNotFoundError, PresetValidationError, resolve_template
    from video_studio.templates import TEMPLATES

    tid = _resolve_template(db, tenant_id, template)
    if tid in TEMPLATES:
        return tid, TEMPLATES[tid]
    try:
        tpl = resolve_template(tenant_id, tid, settings=get_settings())
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found") from exc
    except PresetValidationError as exc:
        raise _unprocessable(
            "template", f"unknown template; choose one of {', '.join(TEMPLATES)} or {AUTO_TEMPLATE}"
        ) from exc
    return tid, tpl


def _recommendation(db: Session, tenant_id: uuid.UUID, half_life_days: float = 30.0) -> dict:
    from video_studio.db import Experiment, ExperimentObservation, ExperimentVariant, PostMetricSnapshot
    from video_studio.experiments import Observation
    from video_studio.post_analytics import experiment_synced_data
    from video_studio.recommend import ExperimentResult, recommend
    from video_studio.templates import DEFAULT_TEMPLATE, TEMPLATES

    exps = db.execute(select(Experiment).where(Experiment.tenant_id == tenant_id)).scalars().all()
    ids = [e.id for e in exps]
    variants: dict = {i: {} for i in ids}
    variant_rows: dict[uuid.UUID, list[ExperimentVariant]] = {i: [] for i in ids}
    observations: dict = {i: [] for i in ids}
    last_seen = {e.id: e.created_at for e in exps}
    if ids:
        for v in db.execute(select(ExperimentVariant).where(ExperimentVariant.experiment_id.in_(ids))).scalars():
            variants[v.experiment_id][v.key] = v.template
            variant_rows[v.experiment_id].append(v)
        for o in db.execute(
            select(ExperimentObservation).where(ExperimentObservation.experiment_id.in_(ids))
        ).scalars():
            observations[o.experiment_id].append(
                Observation(o.variant, o.impressions, o.views, o.watch_seconds, o.likes)
            )
            last_seen[o.experiment_id] = max(last_seen[o.experiment_id], o.recorded_at)
        for e in exps:
            synced = experiment_synced_data(db, tenant_id, e.id, variant_rows[e.id])
            if synced["auto_observations"]:
                observations[e.id].extend(synced["auto_observations"])
                latest_sync = db.execute(
                    select(PostMetricSnapshot.synced_at)
                    .where(
                        PostMetricSnapshot.tenant_id == tenant_id,
                        PostMetricSnapshot.experiment_id == e.id,
                    )
                    .order_by(PostMetricSnapshot.synced_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if latest_sync is not None:
                    last_seen[e.id] = max(last_seen[e.id], latest_sync)
    results = [ExperimentResult(str(i), last_seen[i], variants[i], observations[i]) for i in ids]
    return recommend(results, TEMPLATES, DEFAULT_TEMPLATE, datetime.now(UTC), half_life_days)


def _require_files(job: Job) -> None:
    if job.purged_at is not None:
        raise HTTPException(status.HTTP_410_GONE, "this job's files were deleted after the download was confirmed")


class PurgeRequest(BaseModel):
    # Explicit acknowledgement: deletion cannot be undone, so the client must assert the user saved the video.
    confirm_downloaded: Literal[True]


@app.post("/v1/jobs/{job_id}/purge", response_model=JobOut)
def purge_job(job_id: uuid.UUID, body: PurgeRequest, tenant_id: TenantId, db: DbSession) -> JobOut:
    """Delete a finished job's video and working files after the user confirms they downloaded it."""
    from video_studio.descript_publish import retains_render
    from video_studio.storage import purge_job_files

    job = db.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id).with_for_update())
    if job is None:
        raise HTTPException(404, "job not found")
    if retains_render(db, tenant_id, job_id):
        raise HTTPException(409, "a private publication still uses this render")
    if job.status not in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, "job is still running; cancel it or wait until it finishes")
    from video_studio.db import StudioProject

    if db.scalar(
        select(StudioProject.id).where(
            StudioProject.source_job_id == job_id,
            StudioProject.tenant_id == tenant_id,
            StudioProject.deleted_at.is_(None),
        )
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "a studio project is made from this video; delete the project first"
        )
    if job.purged_at is None:
        s = get_settings()
        purge_job_files(s, tenant_id, job_id)
        job.purged_at = utcnow()
        from video_studio import reference_service

        # A verified direct import transfers ownership of the source to its Studio project.
        if job.kind == reference_service.KIND:
            reference_service.purge(s, tenant_id, job_id)
        elif job.source_upload_id is not None and not (job.options or {}).get("_direct_artifact"):
            _purge_source_upload(db, s, tenant_id, job, job.source_upload_id)
        if (voiceover := (job.options or {}).get("voiceover_upload_id")) and job.source_upload_id is None:
            _purge_source_upload(db, s, tenant_id, job, uuid.UUID(voiceover))
        db.commit()
        audit("job.purged", job_id=str(job_id))
    db.refresh(job)
    return _out(job)


def _purge_source_upload(db: Session, settings, tenant_id: uuid.UUID, job: Job, upload_id: uuid.UUID) -> None:
    """Purging a job also deletes the upload it was made from (its source video or its voiceover), unless another
    unfinished job still needs it."""
    from sqlalchemy import func

    from video_studio.db import Upload, UploadStatus
    from video_studio.ingest import delete_upload_files, uses_upload

    upload = db.scalar(select(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id).with_for_update())
    if upload is None or upload.status == UploadStatus.DELETED:
        return
    busy = db.scalar(
        select(func.count())
        .select_from(Job)
        .where(uses_upload(upload_id), Job.id != job.id, Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
    )
    if busy:
        return
    delete_upload_files(settings, tenant_id, upload.id)
    upload.status, upload.deleted_at = UploadStatus.DELETED, utcnow()
    audit("upload.deleted", upload_id=str(upload.id), via="job.purge")


class DownloadLinks(BaseModel):
    expires_in: int
    files: dict[str, str]


@app.get("/v1/jobs/{job_id}/files", response_model=DownloadLinks)
def job_files(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DownloadLinks:
    job = _owned_job(db, tenant_id, job_id)
    _require_files(job)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "job has not succeeded")
    if job.kind == "studio_publish":
        from video_studio.descript_publish_jobs import private_job_files

        return private_job_files(db, tenant_id, job.id)
    if job.kind == "tool_run":
        from video_studio.tools_api import tool_job_files

        return tool_job_files(job, tenant_id)
    s = get_settings()
    names = available_downloads(job_dir(s.data_dir, tenant_id, job_id), only_existing=job.kind != "video")
    if s.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        store = from_settings(s)
        return DownloadLinks(
            expires_in=s.signed_url_ttl_s,
            files={
                name: store.presigned_get(object_key(tenant_id, job_id, name), s.signed_url_ttl_s, name)
                for name in names
            },
        )
    try:
        links = {
            name: f"{s.public_base_url}/v1/media/" + sign(s.signing_secret, tenant_id, job_id, name, s.signed_url_ttl_s)
            for name in names
        }
    except SigningError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "downloads are not configured") from exc
    return DownloadLinks(expires_in=s.signed_url_ttl_s, files=links)


# Upload routes live in their own module; imported last because it uses TenantId and DbSession from here.
from video_studio.agent_api import router as _agent_router  # noqa: E402
from video_studio.agent_cost_api import router as _agent_cost_router  # noqa: E402
from video_studio.agent_memory_api import router as _agent_memory_router  # noqa: E402
from video_studio.agent_schedule_api import router as _agent_schedule_router  # noqa: E402
from video_studio.asset_api import router as _asset_router  # noqa: E402
from video_studio.audio_polish_api import router as _audio_polish_router  # noqa: E402
from video_studio.auth_api import router as _auth_router  # noqa: E402
from video_studio.automation_api import router as _automation_router  # noqa: E402
from video_studio.avatars_api import router as _avatars_router  # noqa: E402
from video_studio.brand_kit_api import router as _brand_kit_router  # noqa: E402
from video_studio.broll_api import build_router as _broll_router  # noqa: E402
from video_studio.budget_api import router as _budget_router  # noqa: E402
from video_studio.caption_api import router as _caption_router  # noqa: E402
from video_studio.catalog_api import router as _catalog_router  # noqa: E402
from video_studio.channel_api import router as _channel_router  # noqa: E402
from video_studio.channel_studio_api import router as _channel_studio_router  # noqa: E402
from video_studio.characters_api import router as _characters_router  # noqa: E402
from video_studio.clip_sourcing_api import router as _clip_sourcing_router  # noqa: E402
from video_studio.clips_api import router as _clips_router  # noqa: E402
from video_studio.colab_compute_api import router as _colab_compute_router  # noqa: E402
from video_studio.commissioning_api import router as _commissioning_router  # noqa: E402
from video_studio.creative_batch_api import router as _creative_batch_router  # noqa: E402
from video_studio.creative_element_api import router as _creative_element_router  # noqa: E402
from video_studio.creative_render_api import router as _creative_render_router  # noqa: E402
from video_studio.custom_templates_api import router as _custom_templates_router  # noqa: E402
from video_studio.demo_capture_api import router as _demo_capture_router  # noqa: E402
from video_studio.descript_agent_jobs import agent_job_router  # noqa: E402
from video_studio.descript_agent_models import agent_models_router  # noqa: E402
from video_studio.descript_drive_import import router as _drive_import_router  # noqa: E402
from video_studio.descript_export import router as _descript_export_router  # noqa: E402
from video_studio.descript_handoff import browser_router as _handoff_browser_router  # noqa: E402
from video_studio.descript_handoff import router as _descript_handoff_router  # noqa: E402
from video_studio.descript_http import DescriptHTTPError, descript_http_error  # noqa: E402
from video_studio.descript_import import router as _descript_import_router  # noqa: E402
from video_studio.descript_jobs import router as _descript_jobs_router  # noqa: E402
from video_studio.descript_project_list import router as _descript_project_list_router  # noqa: E402
from video_studio.descript_projects import router as _descript_projects_router  # noqa: E402
from video_studio.descript_publish import router as _descript_publish_router  # noqa: E402
from video_studio.descript_publish_jobs import router as _descript_publish_jobs_router  # noqa: E402
from video_studio.descript_search import router as _descript_search_router  # noqa: E402
from video_studio.destinations_api import router as _destinations_router  # noqa: E402
from video_studio.dialogue_api import router as _dialogue_router  # noqa: E402
from video_studio.direct_upload import router as _direct_upload_router  # noqa: E402
from video_studio.director_api import router as _director_router  # noqa: E402
from video_studio.draft_api import router as _draft_router  # noqa: E402
from video_studio.film_api import router as _film_router  # noqa: E402
from video_studio.fish_agent_api import router as _fish_agent_router  # noqa: E402
from video_studio.gallery_api import router as _gallery_router  # noqa: E402
from video_studio.gdrive_api import router as _gdrive_router  # noqa: E402
from video_studio.graphql_api import router as _graphql_router  # noqa: E402
from video_studio.illustrated_api import router as _illustrated_router  # noqa: E402
from video_studio.ingest_transforms import router as _ingest_transforms_router  # noqa: E402
from video_studio.intel_api import router as _intel_router  # noqa: E402
from video_studio.job_events import build_router as _build_job_events_router  # noqa: E402
from video_studio.link_import_api import router as _link_import_router  # noqa: E402
from video_studio.localize_api import build_router as _localize_router  # noqa: E402
from video_studio.longform_api import router as _longform_router  # noqa: E402
from video_studio.media_library_api import router as _media_library_router  # noqa: E402
from video_studio.model3d_api import router as _model3d_router  # noqa: E402
from video_studio.motion_graphics_api import router as _motion_graphics_router  # noqa: E402
from video_studio.music_api import router as _music_router  # noqa: E402
from video_studio.music_video_api import router as _music_video_router  # noqa: E402
from video_studio.post_analytics_api import router as _post_analytics_router  # noqa: E402
from video_studio.preset_api import router as _preset_router  # noqa: E402
from video_studio.public_tools_api import build_router as _public_tools_router  # noqa: E402
from video_studio.publication_api import router as _publication_router  # noqa: E402
from video_studio.reframe_api import router as _reframe_router  # noqa: E402
from video_studio.render_spec_api import router as _render_spec_router  # noqa: E402
from video_studio.render_template_api import router as _render_template_router  # noqa: E402
from video_studio.research_api import router as _research_router  # noqa: E402
from video_studio.researched_scripts_api import router as _researched_scripts_router  # noqa: E402
from video_studio.retention_timeline_api import router as _retention_timeline_router  # noqa: E402
from video_studio.scene_editor_api import router as _scene_editor_router  # noqa: E402
from video_studio.scorecard_api import router as _scorecard_router  # noqa: E402
from video_studio.self_avatars_api import router as _self_avatars_router  # noqa: E402
from video_studio.serve_api import router as _serve_router  # noqa: E402
from video_studio.social_api import router as _social_router  # noqa: E402
from video_studio.spend_api import router as _spend_router  # noqa: E402
from video_studio.storyboard_api import router as _storyboard_router  # noqa: E402
from video_studio.studio.drive_put import router as _drive_put_router  # noqa: E402
from video_studio.studio_api import router as _studio_router  # noqa: E402
from video_studio.studio_workflow_api import router as _studio_workflow_router  # noqa: E402
from video_studio.style_from_url_api import router as _style_from_url_router  # noqa: E402
from video_studio.team_api import router as _team_router  # noqa: E402
from video_studio.tools_api import router as _tools_router  # noqa: E402
from video_studio.transcript_cuts_api import build_router as _transcript_cuts_router  # noqa: E402
from video_studio.upload_api import router as _upload_router  # noqa: E402
from video_studio.visual_styles_api import router as _visual_styles_router  # noqa: E402
from video_studio.voice_cloning_api import router as _voice_cloning_router  # noqa: E402
from video_studio.webhook_api import router as _webhook_router  # noqa: E402
from video_studio.youtube_analytics_api import router as _youtube_analytics_router  # noqa: E402

app.include_router(_upload_router)
app.include_router(_post_analytics_router)
app.include_router(_youtube_analytics_router)
app.include_router(_retention_timeline_router)
app.include_router(_agent_memory_router)
app.include_router(_caption_router)
app.include_router(_clip_sourcing_router)
app.include_router(_clips_router)
app.include_router(_asset_router)
app.include_router(_avatars_router)
app.include_router(_media_library_router)


@app.get("/v1/media/{token}")
def media(token: str) -> FileResponse:
    """Download a finished job or tool-run output file using its short-lived signed token."""
    s = get_settings()
    media_type: str | None = None
    try:
        tenant_id, job_id, name = verify(s.signing_secret, token)
        media_type = DOWNLOADABLE[name]
    except SigningError as exc:
        if str(exc) != "wrong token kind":
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        try:
            tenant_id, job_id, name = verify(s.signing_secret, token, kind="tool_run")
        except SigningError as tool_exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(tool_exc)) from tool_exc
    path = job_dir(s.data_dir, tenant_id, job_id) / name
    if not path.is_file() or path.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    if media_type is None:
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=name)


app.include_router(_broll_router())
app.include_router(_gdrive_router)
app.include_router(_auth_router)
app.include_router(_brand_kit_router)
app.include_router(_team_router)
app.include_router(_characters_router)
app.include_router(_creative_element_router)
app.include_router(_creative_batch_router)
app.include_router(_creative_render_router)
app.include_router(_style_from_url_router)
app.include_router(_custom_templates_router)
app.include_router(_render_spec_router)
app.include_router(_render_template_router)
app.include_router(_storyboard_router)
app.include_router(_scene_editor_router)
app.include_router(_serve_router)
app.include_router(_ingest_transforms_router)
app.include_router(_destinations_router)
app.include_router(_channel_router)
app.include_router(_commissioning_router)
app.include_router(_preset_router)
app.include_router(_visual_styles_router)
app.include_router(_voice_cloning_router)
app.include_router(_publication_router)
app.include_router(_research_router)
app.include_router(_researched_scripts_router)
app.include_router(_scorecard_router)
app.include_router(_social_router)
app.include_router(_direct_upload_router)
app.include_router(_director_router)
app.include_router(_dialogue_router)
app.include_router(_draft_router)
app.include_router(_film_router)
app.include_router(_webhook_router)
app.include_router(_automation_router)
app.include_router(_build_job_events_router())
app.include_router(_catalog_router)
app.include_router(_agent_router)
app.include_router(_agent_schedule_router)
app.include_router(_agent_cost_router)
app.include_router(_budget_router)
app.include_router(_spend_router)
app.include_router(_graphql_router)
app.include_router(_fish_agent_router)
app.include_router(_studio_router)
app.include_router(_studio_workflow_router)
app.include_router(_tools_router)
app.include_router(_reframe_router)
app.include_router(_model3d_router)
app.include_router(_motion_graphics_router)
app.include_router(_music_video_router)
app.include_router(_illustrated_router)
app.include_router(_localize_router())
app.include_router(_audio_polish_router)
app.include_router(_music_router)
app.include_router(_transcript_cuts_router())
app.include_router(_demo_capture_router)
app.include_router(_gallery_router)
app.include_router(_intel_router)
app.include_router(_channel_studio_router)
app.include_router(_colab_compute_router)
app.include_router(_public_tools_router())
app.include_router(_longform_router)
app.include_router(_self_avatars_router)
app.include_router(_link_import_router)

# Native job representations are already used by Studio clients. The compatibility API has its own base.
app.add_exception_handler(DescriptHTTPError, descript_http_error)
app.include_router(agent_models_router(), prefix="/v1/descript")
app.include_router(_descript_projects_router, prefix="/v1/descript")
app.include_router(_descript_project_list_router, prefix="/v1/descript")
app.include_router(_descript_search_router, prefix="/v1/descript")
app.include_router(_drive_import_router)
app.include_router(_drive_put_router)
app.include_router(_descript_publish_router)
app.include_router(_descript_publish_jobs_router, prefix="/v1/descript")
app.include_router(_descript_export_router, prefix="/v1/descript")
app.include_router(_descript_jobs_router, prefix="/v1/descript")
app.include_router(agent_job_router(), prefix="/v1/descript")
app.include_router(_descript_import_router, prefix="/v1/descript")
app.include_router(_descript_handoff_router, prefix="/v1/descript")
app.include_router(_handoff_browser_router, prefix="/v1/studio/partner-handoffs")
