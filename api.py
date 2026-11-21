"""HTTP API, Multi-Tenant SaaS Layer, & Web Dashboard for clip-machine + Grok-style Clip Bot.

Preserves legacy endpoints:
  - POST /clips, GET /clips/{job_id}, GET /clips/{job_id}/download, GET /healthz

Adds Grok-style Clip Bot, Phase 8 Flywheel, & Phase 7b SaaS endpoints:
  - GET  /                                        (Clip Bot Studio dashboard)
  - GET  /landing                                 (Public SaaS marketing & pricing page)
  - POST /v1/clipbot/tenants                      (Admin workspace + initial `cb_` key creation)
  - GET  /v1/clipbot/account                      (Tenant plan, monthly clip seconds usage, quota)
  - POST /v1/clipbot/keys                         (Create scoped `cb_` API key)
  - DELETE /v1/clipbot/keys/{key_id}              (Revoke scoped `cb_` API key)
  - POST /v1/clipbot/billing/webhook              (HMAC-SHA256 Stripe billing webhook, idempotent)
  - POST /v1/clipbot/runs                         (Queue multi-bot clipping run; ?sync=true inline)
  - GET  /v1/clipbot/runs/{job_id}                (Poll run status + created draft IDs)
  - GET  /v1/clipbot/drafts                       (List draft clips in tenant review queue)
  - GET  /v1/clipbot/drafts/{id}                  (Inspect single draft + QA + virality)
  - GET  /v1/clipbot/drafts/{id}/video            (Stream 9:16 MP4 preview)
  - GET  /v1/clipbot/drafts/{id}/srt              (Download verbatim .srt captions)
  - POST /v1/clipbot/drafts/{id}/review           (Approve / reject draft — never auto-publishes)
  - POST /v1/clipbot/drafts/{id}/trim             (Trim start_ms/end_ms & re-render verbatim clip)
  - POST /v1/clipbot/drafts/{id}/handoff          (Hand off APPROVED clip to Notion or Webhook)
  - GET/POST /v1/clipbot/drafts/{id}/flywheel     (Phase 8 quote-card carousels + Markdown blog draft)
  - GET  /v1/clipbot/drafts/{id}/flywheel/cards/* (Stream quote-card PNG with nosniff)
  - GET/POST/DELETE /v1/clipbot/watchlists        (24/7 channel/podcast scouting routines)
"""

from __future__ import annotations

import hmac
import http.client
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from clipbot.asr import ASRError
from clipbot.billing import (
    MAX_STRIPE_WEBHOOK_BYTES,
    QuotaExceededError,
    StripeWebhookError,
    get_plan_quota_seconds,
    parse_stripe_plan_mutation,
    verify_stripe_webhook,
)
from clipbot.cards import SAFE_DRAFT_ID, SAFE_FILENAME, FlywheelError
from clipbot.handoff import HandoffError
from clipbot.models import (
    ASRProviderName,
    CaptionStyleName,
    DraftStatus,
    LayoutMode,
    PipelineRunRequest,
    WatchlistRecord,
)
from clipbot.netguard import (
    SSRFError,
    ensure_contained_path,
    resolve_allowed_media_roots,
    sanitize_error_message,
    validate_and_pin_url,
    validate_local_media_path,
)
from clipbot.pipeline import ClipBotPipeline
from clipbot.tenants import (
    API_KEY_PREFIX,
    DEFAULT_TENANT_ID,
    AuthPrincipal,
    PlanTier,
    generate_tenant_id,
    validate_key_id,
    validate_tenant_id,
)
from clipmaker import build_video, download_clip, parse_time

WORKSPACE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", WORKSPACE_DIR / "outputs"))
DASHBOARD_HTML = WORKSPACE_DIR / "clipbot" / "dashboard.html"
LANDING_HTML = WORKSPACE_DIR / "clipbot" / "landing.html"
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_DEFAULT_PRINCIPAL = AuthPrincipal()


class _BoundedJobStore:
    """Thread-safe bounded job dict that evicts oldest terminal jobs and caps concurrent pending jobs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: OrderedDict[str, dict] = OrderedDict()

    def _limits(self) -> tuple[int, int]:
        max_jobs = max(1, int(os.environ.get("CLIPBOT_MAX_JOBS", "200")))
        max_pending = max(1, int(os.environ.get("CLIPBOT_MAX_PENDING_JOBS", "20")))
        return max_jobs, max_pending

    def create(self, job_id: str, payload: dict) -> None:
        max_jobs, max_pending = self._limits()
        with self._lock:
            active = sum(1 for v in self._items.values() if v.get("status") in ("queued", "running"))
            if active >= max_pending:
                raise HTTPException(429, "too many active jobs; try again shortly")
            while len(self._items) >= max_jobs:
                evicted = False
                for key, val in list(self._items.items()):
                    if val.get("status") in ("done", "failed"):
                        del self._items[key]
                        evicted = True
                        break
                if not evicted:
                    raise HTTPException(429, "job queue is full")
            self._items[job_id] = dict(payload)

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            if job_id in self._items:
                self._items[job_id].update(fields)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            val = self._items.get(job_id)
            return dict(val) if val is not None else None

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class _RateLimiter:
    """Thread-safe sliding-window per-client rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = {}

    def check(self, client_ip: str, bucket: str) -> None:
        limit = int(
            os.environ.get(
                "CLIPBOT_RATE_LIMIT_MUTATE" if bucket == "mutate" else "CLIPBOT_RATE_LIMIT_READ",
                "30" if bucket == "mutate" else "240",
            )
        )
        window_s = max(1.0, float(os.environ.get("CLIPBOT_RATE_LIMIT_WINDOW_S", "60")))
        if limit <= 0:
            return
        now = time.monotonic()
        cutoff = now - window_s
        key = (client_ip or "unknown", bucket)
        with self._lock:
            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, math.ceil(dq[0] + window_s - now))
                raise HTTPException(
                    429,
                    "rate limit exceeded",
                    headers={"Retry-After": str(retry_after)},
                )
            dq.append(now)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


jobs = _BoundedJobStore()
clipbot_jobs = _BoundedJobStore()
_rate_limiter = _RateLimiter()
_executor_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_executor_workers: int = 0


def _get_executor() -> ThreadPoolExecutor:
    global _executor, _executor_workers
    wanted = max(1, min(8, int(os.environ.get("CLIPBOT_MAX_WORKERS", "2"))))
    with _executor_lock:
        if _executor is None or _executor_workers != wanted:
            if _executor is not None:
                _executor.shutdown(wait=False)
            _executor = ThreadPoolExecutor(max_workers=wanted, thread_name_prefix="clipbot-api")
            _executor_workers = wanted
        return _executor


def _reset_runtime_state() -> None:
    jobs.clear()
    clipbot_jobs.clear()
    _rate_limiter.clear()


def _allowed_origins() -> list[str]:
    raw = os.environ.get("CLIPBOT_ALLOWED_ORIGINS", "")
    return [o.strip().rstrip("/").lower() for o in raw.split(",") if o.strip() and o.strip() != "*"]


def _output_dir() -> Path:
    out_dir = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def get_pipeline() -> ClipBotPipeline:
    return ClipBotPipeline(_output_dir())


def _allowed_roots() -> list[Path]:
    return resolve_allowed_media_roots(_output_dir(), WORKSPACE_DIR)


def _parse_tenant_header(raw_header: str | None) -> str | None:
    if raw_header is None:
        return None
    cleaned = raw_header.strip()
    if not cleaned:
        return None
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise HTTPException(403, "invalid X-Tenant-ID header")
    try:
        return validate_tenant_id(cleaned)
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc


def _require_auth(request: Request) -> AuthPrincipal:
    """Resolve admin token, loopback local caller, or scoped `cb_` API key into an `AuthPrincipal`."""
    token = os.environ.get("CLIPBOT_API_TOKEN", "").strip()
    auth_header = request.headers.get("authorization", "")
    presented = ""
    if auth_header.lower().startswith("bearer "):
        presented = auth_header[7:].strip()
    elif request.headers.get("x-api-key"):
        presented = request.headers.get("x-api-key", "").strip()

    override_tid = _parse_tenant_header(request.headers.get("x-tenant-id"))

    if presented.startswith(API_KEY_PREFIX):
        principal = get_pipeline().store.authenticate_api_key(presented)
        if principal is None:
            raise HTTPException(
                401,
                "invalid or revoked API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if override_tid is not None and override_tid != principal.tenant_id:
            raise HTTPException(403, "X-Tenant-ID override requires admin token")
        return principal

    if token:
        if not presented or not hmac.compare_digest(presented, token):
            raise HTTPException(
                401,
                "authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return AuthPrincipal(
            tenant_id=override_tid or DEFAULT_TENANT_ID,
            is_admin=True,
            key_id=None,
        )

    client_host = (request.client.host if request.client else "") or ""
    has_forwarded = any(
        hdr in request.headers
        for hdr in ("x-forwarded-for", "forwarded", "x-real-ip", "cf-connecting-ip", "true-client-ip")
    )
    if client_host not in _LOOPBACK_CLIENTS or has_forwarded:
        raise HTTPException(
            401,
            "CLIPBOT_API_TOKEN required for remote access",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return AuthPrincipal(
        tenant_id=override_tid or DEFAULT_TENANT_ID,
        is_admin=True,
        key_id=None,
    )


def _origin_matches(origin_url: str, host_header: str, allowlist: list[str]) -> bool:
    cleaned = origin_url.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    origin_norm = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    if origin_norm in {a.lower() for a in allowlist}:
        return True
    return bool(host_header and parsed.netloc.lower() == host_header)


def _require_same_origin(request: Request) -> None:
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return

    host_header = (request.headers.get("host") or "").strip().lower()
    allowlist = _allowed_origins()
    sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()

    origin = request.headers.get("origin")
    if origin is not None:
        if not _origin_matches(origin, host_header, allowlist):
            raise HTTPException(403, "origin not allowed")
        return

    referer = request.headers.get("referer")
    if referer is not None:
        if not _origin_matches(referer, host_header, allowlist):
            raise HTTPException(403, "referer origin not allowed")
        return

    if sec_fetch == "cross-site":
        raise HTTPException(403, "cross-site request blocked")


def _rate_limit_read(request: Request) -> None:
    client_ip = (request.client.host if request.client else "unknown") or "unknown"
    _rate_limiter.check(client_ip, "read")


def _rate_limit_mutate(request: Request) -> None:
    client_ip = (request.client.host if request.client else "unknown") or "unknown"
    _rate_limiter.check(client_ip, "mutate")


class _DynamicCORSMiddleware:
    """ASGI wrapper evaluating CLIPBOT_ALLOWED_ORIGINS per request so runtime env changes apply to CORS."""

    def __init__(self, app_asgi) -> None:
        self.app = app_asgi
        self._lock = threading.Lock()
        self._cached_origins: tuple[str, ...] | None = None
        self._cors: CORSMiddleware | None = None

    def _get_cors(self) -> CORSMiddleware:
        origins = tuple(_allowed_origins())
        with self._lock:
            if self._cors is None or self._cached_origins != origins:
                origin_regex = (
                    "(?i:" + "|".join(re.escape(origin) for origin in origins) + ")"
                    if origins
                    else None
                )
                self._cors = CORSMiddleware(
                    self.app,
                    allow_origins=list(origins),
                    allow_origin_regex=origin_regex,
                    allow_credentials=False,
                    allow_methods=["GET", "POST", "DELETE"],
                    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Tenant-ID"],
                )
                self._cached_origins = origins
            return self._cors

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await self._get_cors()(scope, receive, send)


app = FastAPI(title="clip-machine & Clip Bot API", version="0.3.0")
app.add_middleware(_DynamicCORSMiddleware)


# ---------- Public Web UI & SaaS Landing Page ----------


@app.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    return HTMLResponse(
        DASHBOARD_HTML.read_text(encoding="utf-8"),
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/landing", response_class=HTMLResponse, dependencies=[Depends(_rate_limit_read)])
def landing_page() -> HTMLResponse:
    return HTMLResponse(
        LANDING_HTML.read_text(encoding="utf-8"),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        },
    )


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}


# ---------- Phase 7b Multi-Tenant Workspaces, Keys & Stripe Billing ----------


class TenantCreateIn(BaseModel):
    tenant_id: str | None = Field(default=None, max_length=63)
    name: str = Field(min_length=1, max_length=160)
    plan: PlanTier = "free"
    key_label: str = Field(default="default", min_length=1, max_length=80)

    @field_validator("name", "key_label")
    @classmethod
    def _strip_non_blank(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("value must not be blank")
        return clean

    @field_validator("tenant_id")
    @classmethod
    def _validate_optional_tid(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_tenant_id(v)


class ApiKeyCreateIn(BaseModel):
    label: str = Field(default="default", min_length=1, max_length=80)

    @field_validator("label")
    @classmethod
    def _strip_label(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("label must not be blank")
        return clean


@app.post(
    "/v1/clipbot/tenants",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def create_tenant_workspace(
    body: TenantCreateIn,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)],
) -> dict:
    if not principal.is_admin:
        raise HTTPException(403, "admin privileges required to create tenants")
    tid = body.tenant_id or generate_tenant_id(body.name)
    store = get_pipeline().store
    try:
        tenant, key_rec, plaintext_key = store.create_tenant(
            tid,
            body.name,
            plan=body.plan,
            create_initial_key=True,
            key_label=body.key_label,
        )
    except FileExistsError as exc:
        raise HTTPException(409, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc

    quota = get_plan_quota_seconds(tenant.plan)
    return {
        "tenant": {
            **tenant.as_dict(),
            "monthly_clip_seconds_quota": quota,
            "remaining_clip_seconds": max(0, quota - tenant.monthly_clip_seconds_used),
        },
        "api_key": plaintext_key,
        "key": key_rec.as_dict() if key_rec else None,
    }


@app.get(
    "/v1/clipbot/account",
    dependencies=[Depends(_rate_limit_read)],
)
def get_tenant_account(
    principal: Annotated[AuthPrincipal, Depends(_require_auth)],
) -> dict:
    store = get_pipeline().store
    tenant = store.get_tenant(principal.tenant_id)
    if tenant is None:
        raise HTTPException(404, "tenant not found")
    quota = get_plan_quota_seconds(tenant.plan)
    active_keys = store.list_api_keys(principal.tenant_id, include_revoked=False)
    return {
        **tenant.as_dict(),
        "is_admin": principal.is_admin,
        "monthly_clip_seconds_quota": quota,
        "remaining_clip_seconds": max(0, quota - tenant.monthly_clip_seconds_used),
        "active_api_keys": len(active_keys),
        "keys": [k.as_dict() for k in active_keys],
    }


@app.post(
    "/v1/clipbot/keys",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def create_tenant_key(
    principal: Annotated[AuthPrincipal, Depends(_require_auth)],
    body: Annotated[ApiKeyCreateIn | None, Body()] = None,
) -> dict:
    label = body.label if body is not None else "default"
    try:
        key_rec, plaintext = get_pipeline().store.create_api_key(principal.tenant_id, label=label)
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    return {
        "api_key": plaintext,
        "key": key_rec.as_dict(),
    }


@app.delete(
    "/v1/clipbot/keys/{key_id:path}",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def revoke_tenant_key(
    key_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)],
) -> dict:
    if ".." in key_id or "/" in key_id or "\\" in key_id or key_id.strip().startswith("."):
        raise HTTPException(403, "path traversal or hidden key_id is not allowed")
    try:
        safe_key_id = validate_key_id(key_id)
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc

    revoked = get_pipeline().store.revoke_api_key(principal.tenant_id, safe_key_id)
    if not revoked:
        raise HTTPException(404, "API key not found")
    return {"revoked": safe_key_id, "tenant_id": principal.tenant_id}


@app.post(
    "/v1/clipbot/billing/webhook",
    dependencies=[Depends(_rate_limit_mutate)],
)
async def stripe_billing_webhook(request: Request) -> dict:
    cl_header = request.headers.get("content-length")
    if cl_header is not None:
        try:
            if int(cl_header.strip()) > MAX_STRIPE_WEBHOOK_BYTES:
                raise HTTPException(413, "Stripe webhook body exceeds 1 MiB limit")
        except ValueError as exc:
            raise HTTPException(400, "invalid Content-Length header") from exc

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > MAX_STRIPE_WEBHOOK_BYTES:
            raise HTTPException(413, "Stripe webhook body exceeds 1 MiB limit")

    try:
        event = verify_stripe_webhook(
            bytes(buf),
            request.headers.get("stripe-signature"),
            os.environ.get("CLIPBOT_STRIPE_WEBHOOK_SECRET"),
        )
        mutation = parse_stripe_plan_mutation(event)
        return get_pipeline().store.apply_stripe_event(mutation)
    except StripeWebhookError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc


# ---------- Legacy manual quote-clip endpoints ----------


class ClipRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    start: str = Field(min_length=1, max_length=32)
    end: str = Field(min_length=1, max_length=32)
    hashtags: str = Field(min_length=1, max_length=300)
    quote: str = Field(min_length=1, max_length=2000)
    highlight: str | None = Field(default=None, max_length=80)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        clean = v.strip()
        if not clean.startswith(("http://", "https://")):
            raise ValueError("url must use http:// or https://")
        return clean

    @model_validator(mode="after")
    def _validate_times(self) -> ClipRequest:
        s = parse_time(self.start)
        e = parse_time(self.end)
        if e <= s:
            raise ValueError("end must be after start")
        return self


def _run_job(
    job_id: str,
    req: ClipRequest,
    tenant_id: str = DEFAULT_TENANT_ID,
    reserved_secs: int = 0,
) -> None:
    jobs.update(job_id, status="running")
    try:
        output = _output_dir() / f"{job_id}.mp4"
        with tempfile.TemporaryDirectory() as td:
            trimmed = Path(td) / "trimmed.mp4"
            download_clip(req.url, req.start, req.end, trimmed)
            build_video(trimmed, req.hashtags, req.quote, req.highlight, output)
        if reserved_secs == 0:
            dur_s = max(1, math.ceil(parse_time(req.end) - parse_time(req.start)))
            store = get_pipeline().store
            if store.get_tenant(tenant_id) is not None:
                store.record_clip_seconds(tenant_id, dur_s)
        jobs.update(job_id, status="done", output=str(output))
    except Exception as exc:  # noqa: BLE001
        if reserved_secs > 0:
            get_pipeline().store.refund_clip_seconds(tenant_id, reserved_secs)
        jobs.update(job_id, status="failed", error=sanitize_error_message(exc))


@app.post("/clips", dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def create_clip(
    req: ClipRequest,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        validate_and_pin_url(req.url, allow_http=True, allow_loopback=False)
    except SSRFError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc

    est_secs = max(1, math.ceil(parse_time(req.end) - parse_time(req.start)))
    store = get_pipeline().store
    try:
        store.reserve_clip_seconds(
            principal.tenant_id,
            est_secs,
            is_admin=principal.is_admin,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except QuotaExceededError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc

    job_id = uuid.uuid4().hex
    try:
        jobs.create(job_id, {"status": "queued", "tenant_id": principal.tenant_id})
        _get_executor().submit(_run_job, job_id, req, principal.tenant_id, est_secs)
    except Exception:
        store.refund_clip_seconds(principal.tenant_id, est_secs)
        raise
    return {"job_id": job_id, "status": "queued"}


@app.get("/clips/{job_id}", dependencies=[Depends(_rate_limit_read)])
def get_status(
    job_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    job = jobs.get(job_id)
    if not job or job.get("tenant_id", DEFAULT_TENANT_ID) != principal.tenant_id:
        raise HTTPException(404, "job not found")
    return {"job_id": job_id, **{k: v for k, v in job.items() if k not in ("output", "tenant_id")}}


@app.get("/clips/{job_id}/download", dependencies=[Depends(_rate_limit_read)])
def download(
    job_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> FileResponse:
    job = jobs.get(job_id)
    if (
        not job
        or job.get("tenant_id", DEFAULT_TENANT_ID) != principal.tenant_id
        or job.get("status") != "done"
    ):
        raise HTTPException(404, "not ready")
    try:
        safe_path = ensure_contained_path(job["output"], _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "not ready")
    return FileResponse(safe_path, media_type="video/mp4", filename=f"{job_id}.mp4")


# ---------- Grok-style Clip Bot endpoints ----------


class ClipBotRunIn(BaseModel):
    source: str = Field(min_length=1, max_length=2048)
    min_seconds: int = Field(default=20, ge=5, le=300)
    max_seconds: int = Field(default=90, ge=5, le=300)
    max_clips: int = Field(default=5, ge=1, le=20)
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"
    language: str | None = Field(default=None, max_length=32)
    hashtags: str = Field(default="#PodcastClips #Shorts", max_length=300)
    srt_path: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def _validate_bounds(self) -> ClipBotRunIn:
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds must be <= max_seconds")
        return self


class ReviewIn(BaseModel):
    decision: Literal["approved", "rejected", "draft"]
    title: str | None = Field(default=None, max_length=200)


class TrimIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    title: str | None = Field(default=None, max_length=200)
    layout: LayoutMode | None = None
    caption_style: CaptionStyleName | None = None

    @model_validator(mode="after")
    def _validate_window(self) -> TrimIn:
        if self.end_ms <= self.start_ms + 1000:
            raise ValueError("end_ms must be at least 1000ms after start_ms")
        return self


class HandoffIn(BaseModel):
    target: Literal["notion", "webhook"] = "webhook"
    webhook_url: str | None = Field(default=None, max_length=2048)
    notion_database_id: str | None = Field(default=None, max_length=128)
    publish_mode: Literal["draft", "scheduled"] = "draft"


class FlywheelIn(BaseModel):
    formats: list[Literal["1080x1350", "1080x1920", "4:5", "9:16"]] = Field(
        default_factory=lambda: ["1080x1350", "1080x1920"],
        min_length=1,
        max_length=4,
    )


class WatchlistIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    source_type: Literal["youtube_channel", "podcast_rss", "playlist"] = "podcast_rss"
    feed_url: str = Field(min_length=3, max_length=2048)
    interval_minutes: int = Field(default=60, ge=5, le=1440)
    min_seconds: int = Field(default=20, ge=5, le=300)
    max_seconds: int = Field(default=90, ge=5, le=300)
    max_clips: int = Field(default=3, ge=1, le=10)
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("name must not be blank")
        return clean

    @model_validator(mode="after")
    def _validate_watchlist(self) -> WatchlistIn:
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds must be <= max_seconds")
        url = self.feed_url.strip()
        if self.source_type == "youtube_channel" and "://" not in url and "/" not in url:
            if not _YT_CHANNEL_ID_RE.fullmatch(url):
                raise ValueError("youtube_channel ID must match UC[A-Za-z0-9_-]{20,30}")
        elif not url.startswith(("http://", "https://")):
            raise ValueError("feed_url must use http:// or https://")
        self.feed_url = url
        return self


def _prevalidate_run_inputs(body: ClipBotRunIn, roots: list[Path]) -> None:
    src = body.source.strip()
    if src.startswith(("http://", "https://")):
        validate_and_pin_url(src, allow_http=True, allow_loopback=False)
    else:
        media = validate_local_media_path(src, allowed_roots=roots, kind="source")
        if body.asr_provider == "srt" and not body.srt_path:
            sidecar = media.with_suffix(".srt")
            try:
                has_sidecar = sidecar.exists() or sidecar.is_symlink()
            except OSError as exc:
                raise ValueError("invalid srt path") from exc
            if has_sidecar:
                validate_local_media_path(str(sidecar), allowed_roots=roots, kind="srt")
    if body.srt_path:
        validate_local_media_path(body.srt_path, allowed_roots=roots, kind="srt")


def _execute_clipbot_run(
    job_id: str,
    body: ClipBotRunIn,
    roots: list[Path],
    principal: AuthPrincipal,
    pre_reserved_seconds: int = 0,
) -> None:
    clipbot_jobs.update(job_id, status="running")
    entered_pipeline = False
    try:
        pipeline = get_pipeline()
        entered_pipeline = True
        drafts = pipeline.run(
            PipelineRunRequest(
                **body.model_dump(),
                tenant_id=principal.tenant_id,
                is_admin=principal.is_admin,
                pre_reserved_seconds=pre_reserved_seconds,
            ),
            allowed_roots=roots,
            tenant_id=principal.tenant_id,
            is_admin=principal.is_admin,
        )
        clipbot_jobs.update(
            job_id,
            status="done",
            draft_ids=[d.id for d in drafts],
            count=len(drafts),
        )
    except QuotaExceededError as exc:
        if not entered_pipeline and pre_reserved_seconds > 0:
            get_pipeline().store.refund_clip_seconds(principal.tenant_id, pre_reserved_seconds)
        clipbot_jobs.update(
            job_id,
            status="failed",
            error=sanitize_error_message(exc),
            error_code=exc.status_code,
        )
    except Exception as exc:  # noqa: BLE001
        if not entered_pipeline and pre_reserved_seconds > 0:
            get_pipeline().store.refund_clip_seconds(principal.tenant_id, pre_reserved_seconds)
        clipbot_jobs.update(job_id, status="failed", error=sanitize_error_message(exc))


@app.post(
    "/v1/clipbot/runs",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def start_clipbot_run(
    body: ClipBotRunIn,
    sync: Annotated[bool, Query()] = False,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    if body.min_seconds > body.max_seconds:
        raise HTTPException(422, "min_seconds must be <= max_seconds")

    pre_reserved = int(body.min_seconds)
    store = get_pipeline().store
    try:
        store.reserve_clip_seconds(
            principal.tenant_id,
            pre_reserved,
            is_admin=principal.is_admin,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except QuotaExceededError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc

    roots = _allowed_roots()
    try:
        _prevalidate_run_inputs(body, roots)
    except PermissionError as exc:
        store.refund_clip_seconds(principal.tenant_id, pre_reserved)
        raise HTTPException(403, sanitize_error_message(exc)) from exc
    except (SSRFError, ValueError, FileNotFoundError, OSError) as exc:
        store.refund_clip_seconds(principal.tenant_id, pre_reserved)
        raise HTTPException(422, sanitize_error_message(exc)) from exc

    job_id = uuid.uuid4().hex
    try:
        clipbot_jobs.create(
            job_id,
            {"status": "queued", "draft_ids": [], "tenant_id": principal.tenant_id},
        )
    except Exception:
        store.refund_clip_seconds(principal.tenant_id, pre_reserved)
        raise

    if sync:
        _execute_clipbot_run(job_id, body, roots, principal, pre_reserved)
        state = clipbot_jobs.get(job_id) or {"status": "failed", "error": "clipping run failed"}
        if state["status"] == "failed":
            err_code = int(state.get("error_code") or 422)
            raise HTTPException(err_code, state.get("error", "clipping run failed"))
        public_state = {k: v for k, v in state.items() if k not in ("tenant_id", "error_code")}
        return {"job_id": job_id, **public_state}
    try:
        _get_executor().submit(_execute_clipbot_run, job_id, body, roots, principal, pre_reserved)
    except Exception:
        store.refund_clip_seconds(principal.tenant_id, pre_reserved)
        raise
    return {"job_id": job_id, "status": "queued"}


@app.get("/v1/clipbot/runs/{job_id}", dependencies=[Depends(_rate_limit_read)])
def get_clipbot_run(
    job_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    job = clipbot_jobs.get(job_id)
    if not job or job.get("tenant_id", DEFAULT_TENANT_ID) != principal.tenant_id:
        raise HTTPException(404, "clipbot run not found")
    public_job = {k: v for k, v in job.items() if k not in ("tenant_id", "error_code")}
    return {"job_id": job_id, **public_job}


@app.get("/v1/clipbot/drafts", dependencies=[Depends(_rate_limit_read)])
def list_clipbot_drafts(
    status: Annotated[DraftStatus | None, Query()] = None,
    run_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    safe_status = status if isinstance(status, str) else None
    safe_run_id = run_id if isinstance(run_id, str) else None
    safe_limit = limit if isinstance(limit, int) else 50
    drafts = get_pipeline().store.list_drafts(
        status=safe_status,
        run_id=safe_run_id,
        limit=safe_limit,
        tenant_id=principal.tenant_id,
    )
    return {"drafts": [d.as_dict() for d in drafts]}


@app.get("/v1/clipbot/drafts/{draft_id}", dependencies=[Depends(_rate_limit_read)])
def get_clipbot_draft(
    draft_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    draft = get_pipeline().store.get_draft(draft_id, tenant_id=principal.tenant_id)
    if not draft:
        raise HTTPException(404, "draft not found")
    return draft.as_dict()


@app.get("/v1/clipbot/drafts/{draft_id}/video", dependencies=[Depends(_rate_limit_read)])
def stream_draft_video(
    draft_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id, tenant_id=principal.tenant_id)
    if not draft:
        raise HTTPException(404, "draft video not found")
    try:
        safe_path = ensure_contained_path(draft.mp4_path, _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "draft video not found")
    return FileResponse(safe_path, media_type="video/mp4", filename=f"clip_{draft.id}.mp4")


@app.get("/v1/clipbot/drafts/{draft_id}/srt", dependencies=[Depends(_rate_limit_read)])
def download_draft_srt(
    draft_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id, tenant_id=principal.tenant_id)
    if not draft:
        raise HTTPException(404, "draft srt not found")
    try:
        safe_path = ensure_contained_path(draft.srt_path, _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "draft srt not found")
    return FileResponse(safe_path, media_type="application/x-subrip", filename=f"clip_{draft.id}.srt")


@app.post(
    "/v1/clipbot/drafts/{draft_id}/review",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def review_draft(
    draft_id: str,
    body: ReviewIn,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        updated = get_pipeline().review_draft(
            draft_id,
            body.decision,
            title=body.title,
            tenant_id=principal.tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    return updated.as_dict()


@app.post(
    "/v1/clipbot/drafts/{draft_id}/trim",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def trim_draft(
    draft_id: str,
    body: TrimIn,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        updated = get_pipeline().trim_draft(
            draft_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            title=body.title,
            layout=body.layout,
            caption_style=body.caption_style,
            tenant_id=principal.tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except (RuntimeError, OSError, TimeoutError, subprocess.SubprocessError) as exc:
        raise HTTPException(502, sanitize_error_message(exc)) from exc
    return updated.as_dict()


@app.post(
    "/v1/clipbot/drafts/{draft_id}/handoff",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def handoff_draft(
    draft_id: str,
    body: HandoffIn,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        receipt = get_pipeline().handoff_draft(
            draft_id,
            target=body.target,
            webhook_url=body.webhook_url,
            notion_database_id=body.notion_database_id,
            publish_mode=body.publish_mode,
            tenant_id=principal.tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except HandoffError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc
    return receipt.as_dict()


@app.post(
    "/v1/clipbot/drafts/{draft_id}/flywheel",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def generate_draft_flywheel(
    draft_id: str,
    body: Annotated[FlywheelIn | None, Body()] = None,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    req_formats = body.formats if body is not None else ["1080x1350", "1080x1920"]
    try:
        return get_pipeline().generate_flywheel(
            draft_id,
            formats=req_formats,
            tenant_id=principal.tenant_id,
        )
    except PermissionError as exc:
        raise HTTPException(403, sanitize_error_message(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except FlywheelError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, sanitize_error_message(exc)) from exc


@app.get(
    "/v1/clipbot/drafts/{draft_id}/flywheel",
    dependencies=[Depends(_rate_limit_read)],
)
def get_draft_flywheel(
    draft_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        return get_pipeline().get_flywheel(draft_id, tenant_id=principal.tenant_id)
    except PermissionError as exc:
        raise HTTPException(403, sanitize_error_message(exc)) from exc
    except (KeyError, LookupError) as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc


@app.get(
    "/v1/clipbot/drafts/{draft_id}/flywheel/cards/{filename:path}",
    dependencies=[Depends(_rate_limit_read)],
)
def stream_draft_flywheel_card(
    draft_id: str,
    filename: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> FileResponse:
    for seg in (draft_id, filename):
        if ".." in seg or "/" in seg or "\\" in seg or seg.strip().startswith("."):
            raise HTTPException(403, "path traversal or hidden filename is not allowed")
    if not SAFE_DRAFT_ID.fullmatch(draft_id) or not SAFE_FILENAME.fullmatch(filename):
        raise HTTPException(422, "invalid draft_id or card filename")

    draft = get_pipeline().store.get_draft(draft_id, tenant_id=principal.tenant_id)
    if not draft:
        raise HTTPException(404, "draft not found")

    try:
        flywheel_dir = ensure_contained_path(_output_dir() / "flywheel" / draft_id, _output_dir())
        candidate = flywheel_dir / filename
        if candidate.is_symlink():
            raise PermissionError("symlink card files are not allowed")
        safe_path = ensure_contained_path(candidate, flywheel_dir)
    except PermissionError as exc:
        raise HTTPException(403, sanitize_error_message(exc)) from exc

    if not safe_path.is_file():
        raise HTTPException(404, "flywheel card not found")
    return FileResponse(
        safe_path,
        media_type="image/png",
        filename=filename,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/v1/clipbot/watchlists", dependencies=[Depends(_rate_limit_read)])
def list_watchlists(
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    wls = get_pipeline().store.list_watchlists(tenant_id=principal.tenant_id)
    return {"watchlists": [w.as_dict() for w in wls]}


@app.post(
    "/v1/clipbot/watchlists",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def create_watchlist(
    body: WatchlistIn,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    store = get_pipeline().store
    if store.get_tenant(principal.tenant_id) is None:
        raise HTTPException(404, "tenant not found")
    wl = WatchlistRecord(
        id=uuid.uuid4().hex[:12],
        tenant_id=principal.tenant_id,
        **body.model_dump(),
    )
    return store.save_watchlist(wl, tenant_id=principal.tenant_id).as_dict()


@app.post(
    "/v1/clipbot/watchlists/{watchlist_id}/poll",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def poll_watchlist(
    watchlist_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    try:
        pipe = get_pipeline()
        if principal.tenant_id == DEFAULT_TENANT_ID and principal.is_admin:
            drafts = pipe.poll_watchlist(watchlist_id)
        else:
            drafts = pipe.poll_watchlist(
                watchlist_id,
                tenant_id=principal.tenant_id,
                is_admin=principal.is_admin,
            )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except QuotaExceededError as exc:
        raise HTTPException(exc.status_code, sanitize_error_message(exc)) from exc
    except (ValueError, SSRFError, ET.ParseError) as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except (ASRError, RuntimeError, OSError, TimeoutError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        raise HTTPException(502, sanitize_error_message(exc)) from exc
    return {"created": len(drafts), "draft_ids": [d.id for d in drafts]}


@app.delete(
    "/v1/clipbot/watchlists/{watchlist_id}",
    dependencies=[Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def delete_watchlist(
    watchlist_id: str,
    principal: Annotated[AuthPrincipal, Depends(_require_auth)] = _DEFAULT_PRINCIPAL,
) -> dict:
    if not get_pipeline().store.delete_watchlist(watchlist_id, tenant_id=principal.tenant_id):
        raise HTTPException(404, "watchlist not found")
    return {"deleted": watchlist_id}
