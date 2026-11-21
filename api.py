"""HTTP API & Web Dashboard for clip-machine + Grok-style Clip Bot.

Preserves legacy endpoints:
  - POST /clips, GET /clips/{job_id}, GET /clips/{job_id}/download, GET /healthz

Adds Grok-style Clip Bot endpoints & Web UI:
  - GET  /                                  (Clip Bot Studio dashboard)
  - POST /v1/clipbot/runs                   (queue multi-bot clipping run; ?sync=true runs inline)
  - GET  /v1/clipbot/runs/{job_id}          (poll run status + created draft IDs)
  - GET  /v1/clipbot/drafts                 (list draft clips in review queue)
  - GET  /v1/clipbot/drafts/{id}            (inspect single draft + QA + virality)
  - GET  /v1/clipbot/drafts/{id}/video      (stream 9:16 MP4 preview)
  - GET  /v1/clipbot/drafts/{id}/srt        (download verbatim .srt captions)
  - POST /v1/clipbot/drafts/{id}/review     (approve / reject draft — never auto-publishes)
  - POST /v1/clipbot/drafts/{id}/trim       (trim start_ms/end_ms & re-render verbatim clip)
  - POST /v1/clipbot/drafts/{id}/handoff    (hand off APPROVED clip to Notion or signed Webhook)
  - GET/POST/DELETE /v1/clipbot/watchlists  (24/7 channel/podcast scouting routines)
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
from clipmaker import build_video, download_clip, parse_time

WORKSPACE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", WORKSPACE_DIR / "outputs"))
DASHBOARD_HTML = WORKSPACE_DIR / "clipbot" / "dashboard.html"
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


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


def _require_auth(request: Request) -> None:
    token = os.environ.get("CLIPBOT_API_TOKEN", "").strip()
    auth_header = request.headers.get("authorization", "")
    presented = ""
    if auth_header.lower().startswith("bearer "):
        presented = auth_header[7:].strip()
    elif request.headers.get("x-api-key"):
        presented = request.headers.get("x-api-key", "").strip()

    if token:
        if not presented or not hmac.compare_digest(presented, token):
            raise HTTPException(
                401,
                "authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return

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
                    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
                )
                self._cached_origins = origins
            return self._cors

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await self._get_cors()(scope, receive, send)


app = FastAPI(title="clip-machine & Clip Bot API", version="0.2.0")
app.add_middleware(_DynamicCORSMiddleware)


def _output_dir() -> Path:
    out_dir = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def get_pipeline() -> ClipBotPipeline:
    return ClipBotPipeline(_output_dir())


def _allowed_roots() -> list[Path]:
    return resolve_allowed_media_roots(_output_dir(), WORKSPACE_DIR)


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


def _run_job(job_id: str, req: ClipRequest) -> None:
    jobs.update(job_id, status="running")
    try:
        output = _output_dir() / f"{job_id}.mp4"
        with tempfile.TemporaryDirectory() as td:
            trimmed = Path(td) / "trimmed.mp4"
            download_clip(req.url, req.start, req.end, trimmed)
            build_video(trimmed, req.hashtags, req.quote, req.highlight, output)
        jobs.update(job_id, status="done", output=str(output))
    except Exception as exc:  # noqa: BLE001
        jobs.update(job_id, status="failed", error=sanitize_error_message(exc))


@app.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML.read_text(encoding="utf-8"))


@app.post("/clips", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def create_clip(req: ClipRequest) -> dict:
    try:
        validate_and_pin_url(req.url, allow_http=True, allow_loopback=False)
    except SSRFError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    job_id = uuid.uuid4().hex
    jobs.create(job_id, {"status": "queued"})
    _get_executor().submit(_run_job, job_id, req)
    return {"job_id": job_id, "status": "queued"}


@app.get("/clips/{job_id}", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def get_status(job_id: str) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return {"job_id": job_id, **{k: v for k, v in job.items() if k != "output"}}


@app.get("/clips/{job_id}/download", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def download(job_id: str) -> FileResponse:
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(404, "not ready")
    try:
        safe_path = ensure_contained_path(job["output"], _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "not ready")
    return FileResponse(safe_path, media_type="video/mp4", filename=f"{job_id}.mp4")


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}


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


def _execute_clipbot_run(job_id: str, body: ClipBotRunIn, roots: list[Path]) -> None:
    clipbot_jobs.update(job_id, status="running")
    try:
        pipeline = get_pipeline()
        drafts = pipeline.run(PipelineRunRequest(**body.model_dump()), allowed_roots=roots)
        clipbot_jobs.update(
            job_id,
            status="done",
            draft_ids=[d.id for d in drafts],
            count=len(drafts),
        )
    except Exception as exc:  # noqa: BLE001
        clipbot_jobs.update(job_id, status="failed", error=sanitize_error_message(exc))


@app.post("/v1/clipbot/runs", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def start_clipbot_run(body: ClipBotRunIn, sync: Annotated[bool, Query()] = False) -> dict:
    if body.min_seconds > body.max_seconds:
        raise HTTPException(422, "min_seconds must be <= max_seconds")
    roots = _allowed_roots()
    try:
        _prevalidate_run_inputs(body, roots)
    except PermissionError as exc:
        raise HTTPException(403, sanitize_error_message(exc)) from exc
    except (SSRFError, ValueError, FileNotFoundError, OSError) as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc

    job_id = uuid.uuid4().hex
    clipbot_jobs.create(job_id, {"status": "queued", "draft_ids": []})
    if sync:
        _execute_clipbot_run(job_id, body, roots)
        state = clipbot_jobs.get(job_id) or {"status": "failed", "error": "clipping run failed"}
        if state["status"] == "failed":
            raise HTTPException(422, state.get("error", "clipping run failed"))
        return {"job_id": job_id, **state}
    _get_executor().submit(_execute_clipbot_run, job_id, body, roots)
    return {"job_id": job_id, "status": "queued"}


@app.get("/v1/clipbot/runs/{job_id}", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def get_clipbot_run(job_id: str) -> dict:
    job = clipbot_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "clipbot run not found")
    return {"job_id": job_id, **job}


@app.get("/v1/clipbot/drafts", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def list_clipbot_drafts(
    status: Annotated[DraftStatus | None, Query()] = None,
    run_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict:
    drafts = get_pipeline().store.list_drafts(status=status, run_id=run_id, limit=limit)
    return {"drafts": [d.as_dict() for d in drafts]}


@app.get("/v1/clipbot/drafts/{draft_id}", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def get_clipbot_draft(draft_id: str) -> dict:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft:
        raise HTTPException(404, "draft not found")
    return draft.as_dict()


@app.get("/v1/clipbot/drafts/{draft_id}/video", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def stream_draft_video(draft_id: str) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft:
        raise HTTPException(404, "draft video not found")
    try:
        safe_path = ensure_contained_path(draft.mp4_path, _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "draft video not found")
    return FileResponse(safe_path, media_type="video/mp4", filename=f"clip_{draft.id}.mp4")


@app.get("/v1/clipbot/drafts/{draft_id}/srt", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def download_draft_srt(draft_id: str) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft:
        raise HTTPException(404, "draft srt not found")
    try:
        safe_path = ensure_contained_path(draft.srt_path, _output_dir())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not safe_path.is_file():
        raise HTTPException(404, "draft srt not found")
    return FileResponse(safe_path, media_type="application/x-subrip", filename=f"clip_{draft.id}.srt")


@app.post("/v1/clipbot/drafts/{draft_id}/review", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def review_draft(draft_id: str, body: ReviewIn) -> dict:
    try:
        updated = get_pipeline().review_draft(draft_id, body.decision, title=body.title)
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    return updated.as_dict()


@app.post("/v1/clipbot/drafts/{draft_id}/trim", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def trim_draft(draft_id: str, body: TrimIn) -> dict:
    try:
        updated = get_pipeline().trim_draft(
            draft_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            title=body.title,
            layout=body.layout,
            caption_style=body.caption_style,
        )
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except (RuntimeError, OSError, TimeoutError, subprocess.SubprocessError) as exc:
        raise HTTPException(502, sanitize_error_message(exc)) from exc
    return updated.as_dict()


@app.post("/v1/clipbot/drafts/{draft_id}/handoff", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def handoff_draft(draft_id: str, body: HandoffIn) -> dict:
    try:
        receipt = get_pipeline().handoff_draft(
            draft_id,
            target=body.target,
            webhook_url=body.webhook_url,
            notion_database_id=body.notion_database_id,
            publish_mode=body.publish_mode,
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
    dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)],
)
def generate_draft_flywheel(
    draft_id: str,
    body: Annotated[FlywheelIn | None, Body()] = None,
) -> dict:
    req_formats = body.formats if body is not None else ["1080x1350", "1080x1920"]
    try:
        return get_pipeline().generate_flywheel(draft_id, formats=req_formats)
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
    dependencies=[Depends(_require_auth), Depends(_rate_limit_read)],
)
def get_draft_flywheel(draft_id: str) -> dict:
    try:
        return get_pipeline().get_flywheel(draft_id)
    except PermissionError as exc:
        raise HTTPException(403, sanitize_error_message(exc)) from exc
    except (KeyError, LookupError) as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc


@app.get(
    "/v1/clipbot/drafts/{draft_id}/flywheel/cards/{filename:path}",
    dependencies=[Depends(_require_auth), Depends(_rate_limit_read)],
)
def stream_draft_flywheel_card(draft_id: str, filename: str) -> FileResponse:
    for seg in (draft_id, filename):
        if ".." in seg or "/" in seg or "\\" in seg or seg.strip().startswith("."):
            raise HTTPException(403, "path traversal or hidden filename is not allowed")
    if not SAFE_DRAFT_ID.fullmatch(draft_id) or not SAFE_FILENAME.fullmatch(filename):
        raise HTTPException(422, "invalid draft_id or card filename")

    draft = get_pipeline().store.get_draft(draft_id)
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


@app.get("/v1/clipbot/watchlists", dependencies=[Depends(_require_auth), Depends(_rate_limit_read)])
def list_watchlists() -> dict:
    return {"watchlists": [w.as_dict() for w in get_pipeline().store.list_watchlists()]}


@app.post("/v1/clipbot/watchlists", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def create_watchlist(body: WatchlistIn) -> dict:
    wl = WatchlistRecord(id=uuid.uuid4().hex[:12], **body.model_dump())
    return get_pipeline().store.save_watchlist(wl).as_dict()


@app.post("/v1/clipbot/watchlists/{watchlist_id}/poll", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def poll_watchlist(watchlist_id: str) -> dict:
    try:
        drafts = get_pipeline().poll_watchlist(watchlist_id)
    except KeyError as exc:
        raise HTTPException(404, sanitize_error_message(exc)) from exc
    except (ValueError, SSRFError, ET.ParseError) as exc:
        raise HTTPException(422, sanitize_error_message(exc)) from exc
    except (ASRError, RuntimeError, OSError, TimeoutError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        raise HTTPException(502, sanitize_error_message(exc)) from exc
    return {"created": len(drafts), "draft_ids": [d.id for d in drafts]}


@app.delete("/v1/clipbot/watchlists/{watchlist_id}", dependencies=[Depends(_require_auth), Depends(_require_same_origin), Depends(_rate_limit_mutate)])
def delete_watchlist(watchlist_id: str) -> dict:
    if not get_pipeline().store.delete_watchlist(watchlist_id):
        raise HTTPException(404, "watchlist not found")
    return {"deleted": watchlist_id}
