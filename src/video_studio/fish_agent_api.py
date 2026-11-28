"""FastAPI routes for the Fish Audio WhatsApp Voice Agent & unified Studio action entrance point."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, ValidationError, field_validator

from video_studio.agent import tools as agent_tools
from video_studio.api import DbSession, JobCreate, TenantId, current_tenant, job_files, list_jobs
from video_studio.config import get_settings
from video_studio.db import JobStatus
from video_studio.draft_api import list_drafts
from video_studio.fish_agent import (
    DEFAULT_AGENT_NAME,
    DEFAULT_VOICE_ID,
    FISH_API_BASE_URL,
    FishAgentClient,
    FishAgentError,
    FishWebhookSignatureError,
    mark_event_seen,
    normalize_agent_tts_model,
    resolve_studio_base_url,
    run_voice_research,
    verify_fish_webhook,
)
from video_studio.llm_budget import spend_llm_call
from video_studio.observability import audit
from video_studio.validation_errors import public_errors

log = logging.getLogger(__name__)
router = APIRouter()

# What a caller sees when the voice agent service refuses or fails. The upstream text (Fish Audio's error body) can
# repeat the agent id, timezone or topic the caller sent, so it is logged on the server and never returned.
_REFUSED_DETAIL = {
    402: "the voice agent service needs a payment change before this request can run",
    409: "the voice agent service reports a conflict with this request",
    422: "the voice agent service refused this request",
    429: "the voice agent service is rate limiting; retry later",
    502: "the voice agent service failed; retry later",
    503: "the voice agent service is unavailable; retry later",
}


def _refused(exc: FishAgentError, fallback: int = status.HTTP_502_BAD_GATEWAY) -> HTTPException:
    """`fallback` is for an error with no upstream status (a local check or a network failure); any other upstream
    status the table does not list is an upstream failure, so it is a 502."""
    if exc.status_code is None:
        code = fallback
    else:
        code = exc.status_code if exc.status_code in _REFUSED_DETAIL else status.HTTP_502_BAD_GATEWAY
    log.warning("voice agent call refused (HTTP %s): %s", code, exc)
    return HTTPException(code, _REFUSED_DETAIL.get(code, _REFUSED_DETAIL[502]))


_PREVIEW_COOKIE_NAME = "vs_preview_session"
_PREVIEW_COOKIE_SECRET = secrets.token_bytes(32)
_TUNNEL_HEADERS = (
    "cf-ray",
    "cf-connecting-ip",
    "cf-visitor",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "true-client-ip",
    "x-real-ip",
)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
_LOOPBACK_CLIENTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _is_direct_loopback(request: Request) -> bool:
    """Return True only when the request arrives directly over local loopback without any tunnel/proxy headers."""
    for hdr in _TUNNEL_HEADERS:
        if request.headers.get(hdr):
            return False
    host_header = request.headers.get("host", "")
    try:
        hostname = (urlsplit(f"//{host_header}").hostname or "").lower()
    except ValueError:
        return False
    if hostname not in _LOOPBACK_HOSTS:
        return False
    client_host = (request.client.host if request.client else "").lower()
    return client_host in _LOOPBACK_CLIENTS


def _require_direct_loopback(request: Request) -> None:
    if not _is_direct_loopback(request):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


def _require_same_origin(request: Request) -> None:
    """Reject cross-origin browser requests against local preview helper endpoints."""
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin preview request refused")
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        try:
            origin_host = (urlsplit(origin).hostname or "").lower()
        except ValueError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin preview request refused") from exc
        if origin_host not in _LOOPBACK_HOSTS:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin preview request refused")


def _load_local_preview_api_key() -> str | None:
    """Read the private local-preview tenant key from disk without ever exposing it to browser HTML/JS."""
    explicit = (os.environ.get("VS_LOCAL_PREVIEW_KEY_FILE") or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            return None
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return raw if raw.startswith("vs_") else None

    s = get_settings()
    candidates: list[Path] = []
    if s.data_dir:
        try:
            candidates.append(Path(s.data_dir).expanduser().resolve().parent / "api-key")
        except OSError:
            pass
    if "local-preview" in str(s.data_dir) or "filmfusion_preview" in str(s.database_url):
        candidates.append(Path.home() / "Library/Application Support/FilmFusion/local-preview/api-key")

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if raw.startswith("vs_"):
            return raw
    return None


def _mint_preview_csrf() -> tuple[str, str]:
    nonce = secrets.token_urlsafe(24)
    sig = hmac.new(_PREVIEW_COOKIE_SECRET, nonce.encode("ascii"), hashlib.sha256).hexdigest()
    return nonce, f"{nonce}.{sig}"


def _verify_preview_csrf(cookie_val: str | None, header_val: str | None) -> bool:
    if not cookie_val or not header_val or "." not in cookie_val:
        return False
    nonce, sig = cookie_val.split(".", 1)
    expected_sig = hmac.new(_PREVIEW_COOKIE_SECRET, nonce.encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(nonce, header_val.strip()) and hmac.compare_digest(sig, expected_sig)


def _resolve_preview_tenant(
    request: Request,
    db: DbSession,
    authorization: str | None = None,
) -> uuid.UUID:
    if authorization and authorization.startswith("Bearer ") and authorization[7:].strip():
        return current_tenant(request, db, authorization=authorization)
    _require_direct_loopback(request)
    _require_same_origin(request)
    if not _verify_preview_csrf(request.cookies.get(_PREVIEW_COOKIE_NAME), request.headers.get("x-preview-csrf")):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Paste your FilmFusion vs_... API key or reload http://127.0.0.1:8000/fish-agent/preview",
        )
    raw_key = _load_local_preview_api_key()
    if raw_key:
        override = request.app.dependency_overrides.get(current_tenant)
        if override is not None:
            return override()
        return current_tenant(request, db, authorization=f"Bearer {raw_key}")
    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Local preview API key not found; paste your vs_... API key",
    )


class ResearchRequest(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    mode: Literal["auto", "general", "medical"] = "auto"

    @field_validator("topic")
    @classmethod
    def _clean(cls, v: str) -> str:
        return JobCreate._clean(v)


class ResearchSourceOut(BaseModel):
    id: str
    kind: str
    title: str
    year: int | None = None
    url: str


class ResearchOut(BaseModel):
    topic: str
    mode_used: Literal["general", "medical"]
    medical: bool
    title: str
    summary: str
    key_points: list[str]
    suggested_angles: list[str]
    script_preview: str
    sources: list[ResearchSourceOut]
    disclaimer: str | None = None


class StudioActionRequest(BaseModel):
    action: str = Field(min_length=1, max_length=80)
    arguments: dict[str, Any] | str | None = None
    confirm: bool = False


class StudioActionOut(BaseModel):
    ok: bool
    action: str
    result: Any


class VoiceSessionRequest(BaseModel):
    client_timezone: str | None = Field(default=None, max_length=64)
    agent_id: str | None = Field(default=None, max_length=128)


def _catalog_actions() -> list[dict[str, Any]]:
    items = [
        {
            "name": "research_topic",
            "description": "Research a topic or medical/peptide subject and return spoken findings and video angles.",
            "paid": False,
            "needs_confirmation": False,
        }
    ]
    for t in agent_tools.TOOLS:
        if t.always_ask:
            continue
        items.append(
            {
                "name": t.name,
                "description": t.description,
                "paid": t.paid,
                "needs_confirmation": t.needs_grant,
            }
        )
    return items


@router.get("/v1/fish-agent/status")
def fish_agent_status(_tenant_id: TenantId) -> dict[str, Any]:
    """Return the Fish Audio WhatsApp Voice Agent entrance-point configuration and all supported Studio actions."""
    s = get_settings()
    base = resolve_studio_base_url(None, s)
    return {
        "configured": bool(s.fish_api_key.strip()),
        "agent_id": s.fish_agent_id or None,
        "voice_id": s.fish_audio_voice or DEFAULT_VOICE_ID,
        "tts_model": normalize_agent_tts_model(s.fish_audio_tts_model),
        "webhook_secret_configured": bool(s.fish_webhook_secret.strip()),
        "studio_base_url": base,
        "inbound_webhook_url": f"{base}/v1/fish-agent/webhooks/inbound",
        "events_webhook_url": f"{base}/v1/fish-agent/webhooks/events",
        "action_webhook_url": f"{base}/v1/fish-agent/action",
        "whatsapp_webhook_callback_url": f"{FISH_API_BASE_URL}/webhooks/whatsapp",
        "actions": _catalog_actions(),
    }


@router.post("/v1/fish-agent/session")
def create_fish_voice_session(
    body: VoiceSessionRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Mint a short-lived LiveKit WebRTC `SessionToken` for talking to the FilmFusion Studio Agent."""
    db.rollback()
    s = get_settings()
    if not s.fish_api_key.strip():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Fish Audio voice agent is not configured")
    try:
        with FishAgentClient(s.fish_api_key) as client:
            target_agent = (body.agent_id or s.fish_agent_id or "").strip()
            if not target_agent:
                for item in client.list_agents():
                    if item.get("name") == DEFAULT_AGENT_NAME:
                        target_agent = str(item.get("agent_id") or item.get("id") or "")
                        break
            if not target_agent:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "no FilmFusion Studio Agent found; run `video-studio fish-agent setup` first",
                )
            token_payload = client.create_session(
                target_agent,
                end_user_id=str(tenant_id),
                client_timezone=body.client_timezone,
                dynamic_variables={
                    "channel": "web_preview",
                    "studio_name": "FilmFusion Video Studio",
                },
            )
    except FishAgentError as exc:
        raise _refused(exc) from exc
    audit("fish_agent.session_created", session_id=str(token_payload.get("session_id") or ""))
    return token_payload


@router.post("/v1/fish-agent/action", response_model=StudioActionOut)
def fish_agent_action(body: StudioActionRequest, tenant_id: TenantId, db: DbSession) -> StudioActionOut:
    """Unified voice entrance-point gateway that dispatches any FilmFusion Studio tool for the authenticated tenant."""
    raw_args: dict[str, Any] = {}
    if isinstance(body.arguments, dict):
        raw_args = body.arguments
    elif isinstance(body.arguments, str) and body.arguments.strip():
        try:
            parsed = json.loads(body.arguments)
        except json.JSONDecodeError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "arguments must be a valid JSON object") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "arguments JSON must be an object")
        raw_args = parsed

    action_name = body.action.strip()
    if action_name == "research_topic":
        db.rollback()
        try:
            req = ResearchRequest.model_validate(raw_args)
            spend_llm_call(db, tenant_id, "research")  # the same paid research as POST /v1/research
            res = run_voice_research(req.topic, mode=req.mode, settings=get_settings())
        except ValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(exc.errors())) from exc
        except FishAgentError as exc:
            raise _refused(exc, status.HTTP_422_UNPROCESSABLE_CONTENT) from exc
        audit("fish_agent.action", action=action_name, ok=True)
        return StudioActionOut(ok=True, action=action_name, result=res)

    tool = next((t for t in agent_tools.TOOLS if t.name == action_name), None)
    if tool is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "not a studio action; see GET /v1/agent/tools")
    if tool.always_ask:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "this action requires an artifact-specific user review outside the voice action gateway",
        )
    if tool.needs_grant and not body.confirm:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{action_name} requires explicit caller confirmation; ask the caller and retry with confirm=true",
        )
    try:
        params = tool.params.model_validate(raw_args)
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(exc.errors())) from exc

    ctx = agent_tools.Context(
        tenant_id=tenant_id,
        run_id=uuid.uuid4(),
        tool_use_id=f"fish:{action_name}:{uuid.uuid4().hex[:12]}",
        db=db,
    )
    try:
        out = tool.handler(ctx, params)
    except ValidationError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(exc.errors())) from exc
    audit("fish_agent.action", action=action_name, ok=True)
    return StudioActionOut(ok=True, action=action_name, result=jsonable_encoder(out))


@router.post("/v1/research", response_model=ResearchOut)
def research_topic(body: ResearchRequest, tenant_id: TenantId, db: DbSession) -> ResearchOut:
    """Research a video topic or medical/peptide subject and return a concise summary, key facts, and video angles.

    Each call counts against the plan's monthly LLM budget (429 with Retry-After when used up), failed calls too."""
    db.rollback()  # release any open transaction before external research / LLM calls
    spend_llm_call(db, tenant_id, "research")
    settings = get_settings()
    try:
        result = run_voice_research(body.topic, mode=body.mode, settings=settings)
    except FishAgentError as exc:
        raise _refused(exc, status.HTTP_422_UNPROCESSABLE_CONTENT) from exc
    audit("research.completed", mode=result["mode_used"], medical=result["medical"], sources=len(result["sources"]))
    return ResearchOut.model_validate(result)


async def _parse_fish_webhook(request: Request) -> dict[str, Any]:
    payload = await request.body()
    secret = get_settings().fish_webhook_secret.strip()
    sig = request.headers.get("x-fish-webhook-signature")
    if secret:
        try:
            return verify_fish_webhook(payload, sig, secret)
        except FishWebhookSignatureError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    try:
        data = json.loads(payload.decode("utf-8")) if payload else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON payload") from exc
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "webhook body must be a JSON object")
    return data


@router.post("/v1/fish-agent/webhooks/inbound")
async def fish_agent_inbound_webhook(request: Request) -> dict[str, Any]:
    """Fish Audio `call.inbound` conversation-init webhook for WhatsApp and telephony calls."""
    event = await _parse_fish_webhook(request)
    from_number = str(event.get("from_number") or "caller")
    to_number = str(event.get("to_number") or "")
    channel = str(event.get("channel") or "whatsapp")
    session_id = str(event.get("session_id") or "")
    audit(
        "fish_agent.call_inbound",
        session_id=session_id,
        channel=channel,
    )
    return {
        "dynamic_variables": {
            "caller_number": from_number,
            "called_number": to_number,
            "channel": channel,
            "studio_name": "FilmFusion Video Studio",
        }
    }


@router.post("/v1/fish-agent/webhooks/events")
async def fish_agent_events_webhook(request: Request) -> dict[str, Any]:
    """Fish Audio post-call (`call.ended`, `call.analyzed`) webhook receiver with signature verification."""
    event = await _parse_fish_webhook(request)
    event_id = str(event.get("event_id") or "").strip() or None
    event_type = str(event.get("event_type") or "unknown")
    session_id = str(event.get("session_id") or "")
    duplicate = mark_event_seen(event_id)
    if not duplicate:
        audit(
            "fish_agent.event_received",
            event_id=event_id or "",
            event_type=event_type,
            session_id=session_id,
            channel=str(event.get("channel") or ""),
        )
    return {
        "received": True,
        "duplicate": duplicate,
        "event_type": event_type,
        "session_id": session_id,
    }


_PREVIEW_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link rel="icon" href="data:," />
  <title>FilmFusion — Live Voice & WhatsApp Agent Preview</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0d12;
      --card: #131722;
      --border: #232a3b;
      --text: #eef2ff;
      --muted: #94a3b8;
      --accent: #7c3aed;
      --accent-hover: #6d28d9;
      --ok: #10b981;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at top right, #1e1b4b 0%, var(--bg) 45%);
      color: var(--text);
      min-height: 100vh;
      padding: 28px 24px 120px;
    }
    .wrap { max-width: 1120px; margin: 0 auto; }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 24px;
    }
    h1 { margin: 0; font-size: 24px; letter-spacing: -0.02em; }
    .sub { color: var(--muted); font-size: 14px; margin-top: 4px; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      background: rgba(124, 58, 237, 0.16);
      border: 1px solid rgba(124, 58, 237, 0.45);
      color: #ddd6fe;
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); }
    .grid {
      display: grid;
      grid-template-columns: 1fr 1.25fr;
      gap: 20px;
    }
    @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 20px;
    }
    .card h2 { margin: 0 0 12px; font-size: 16px; }
    label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
    .row { display: flex; gap: 8px; }
    input[type="password"], input[type="text"] {
      flex: 1;
      background: #0b0d12;
      border: 1px solid var(--border);
      color: var(--text);
      padding: 10px 12px;
      border-radius: 10px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 13px;
    }
    button, .btn {
      background: var(--accent);
      color: white;
      border: none;
      padding: 10px 16px;
      border-radius: 10px;
      font-weight: 600;
      font-size: 13px;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }
    button:hover, .btn:hover { background: var(--accent-hover); }
    button.secondary, .btn.secondary {
      background: #1e2434;
      border: 1px solid var(--border);
      color: var(--text);
    }
    .auto-banner {
      display: flex;
      align-items: center;
      gap: 10px;
      background: rgba(16, 185, 129, 0.12);
      border: 1px solid rgba(16, 185, 129, 0.35);
      color: #a7f3d0;
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 13px;
      margin-bottom: 12px;
    }
    details.key-override {
      margin-top: 10px;
      font-size: 12px;
      color: var(--muted);
    }
    details.key-override summary {
      cursor: pointer;
      user-select: none;
      margin-bottom: 8px;
    }
    .prompts { display: flex; flex-direction: column; gap: 8px; margin-top: 14px; }
    .prompt-chip {
      width: 100%;
      text-align: left;
      background: #0e121b;
      border: 1px solid var(--border);
      padding: 10px 12px;
      border-radius: 10px;
      font-size: 13px;
      color: #cbd5e1;
      font-weight: 400;
      display: block;
    }
    .prompt-chip:hover {
      background: #151b28;
      border-color: rgba(124, 58, 237, 0.55);
    }
    .prompt-chip strong { color: #c4b5fd; display: block; font-size: 11px; margin-bottom: 2px; }
    .list { display: flex; flex-direction: column; gap: 10px; }
    .item {
      background: #0e121b;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px;
      font-size: 13px;
    }
    .item-head { display: flex; justify-content: space-between; gap: 8px; font-weight: 600; }
    .pill {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 999px;
      background: #1e293b;
      color: #cbd5e1;
    }
    .pill.succeeded { background: rgba(16, 185, 129, 0.18); color: #6ee7b7; }
    .pill.running, .pill.queued { background: rgba(245, 158, 11, 0.18); color: #fcd34d; }
    .pill.failed { background: rgba(239, 68, 68, 0.18); color: #fca5a5; }
    .log {
      margin-top: 12px;
      background: #090b10;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      color: var(--muted);
      max-height: 160px;
      overflow-y: auto;
      white-space: pre-wrap;
    }
    video {
      width: 100%;
      max-width: 240px;
      border-radius: 10px;
      margin-top: 10px;
      border: 1px solid var(--border);
    }
    fish-agent {
      --fish-accent: #7c3aed;
      --fish-orb-color-1: #c4b5fd;
      --fish-orb-color-2: #4c1d95;
      --fish-radius: 18px;
      --fish-offset-x: 28px;
      --fish-offset-y: 28px;
    }
  </style>
</head>
<body data-auto-connected="__AUTO_CONNECTED__" data-preview-csrf="__PREVIEW_CSRF__">
  <div class="wrap">
    <header>
      <div>
        <h1>FilmFusion — Live Voice & WhatsApp Agent Preview</h1>
        <div class="sub">
          Talk by microphone or text to the live Fish Audio agent connected directly to your local FilmFusion Studio.
        </div>
      </div>
      <div style="display:flex; gap:10px; align-items:center;">
        <span class="badge"><span class="dot"></span> <span id="conn-state">Ready</span></span>
        <a class="btn secondary" href="http://127.0.0.1:3000" target="_blank" rel="noreferrer">
          Open Studio Dashboard (:3000)
        </a>
      </div>
    </header>

    <div class="grid">
      <div style="display:flex; flex-direction:column; gap:18px;">
        <div class="card">
          <h2>1. Start Voice or Text Call</h2>
          <div id="auto-banner" class="auto-banner" style="display:none;">
            <span class="dot"></span>
            <span>Auto-connected to your local FilmFusion preview tenant — ready to call or message immediately!</span>
          </div>
          <div id="manual-key-section">
            <label for="api-key">FilmFusion Tenant API Key (stored in sessionStorage only)</label>
            <div class="row">
              <input id="api-key" type="password" placeholder="vs_..." autocomplete="off" />
              <button id="save-btn" type="button">Connect</button>
            </div>
          </div>
          <details id="override-details" class="key-override" style="display:none;">
            <summary>Use a different tenant API key (optional)</summary>
            <div class="row">
              <input
                id="override-api-key"
                type="password"
                placeholder="vs_... (leave blank for local preview)"
                autocomplete="off"
              />
              <button id="override-save-btn" type="button" class="secondary">Apply</button>
            </div>
          </details>
          <div style="margin-top:12px; display:flex; gap:10px; flex-wrap:wrap;">
            <button id="open-widget-btn" type="button">Open Voice Call Widget</button>
            <button id="refresh-btn" type="button" class="secondary">Refresh Feed</button>
          </div>
          <div class="log" id="event-log">Initializing FilmFusion Studio Voice Agent preview...</div>
        </div>

        <div class="card">
          <h2>2. Things to Say on the Call (click to copy)</h2>
          <div class="prompts">
            <button
              type="button"
              class="prompt-chip"
              data-prompt="Research how octopuses camouflage in the ocean and give me 3 video angles."
            >
              <strong>RESEARCH</strong>
              "Research how octopuses camouflage in the ocean and give me 3 video angles."
            </button>
            <button
              type="button"
              class="prompt-chip"
              data-prompt="Create a multi-scene script draft about why honeybees build hexagonal combs."
            >
              <strong>SCRIPT DRAFT</strong>
              "Create a multi-scene script draft about why honeybees build hexagonal combs."
            </button>
            <button
              type="button"
              class="prompt-chip"
              data-prompt="Start rendering a bold vertical video about 3 facts on deep sea bioluminescence."
            >
              <strong>MAKE A 9:16 VIDEO</strong>
              "Start rendering a bold vertical video about 3 facts on deep sea bioluminescence."
            </button>
            <button
              type="button"
              class="prompt-chip"
              data-prompt="Check my account usage, list my templates, and tell me the status of my recent videos."
            >
              <strong>FULL STUDIO GATEWAY</strong>
              "Check my account usage, list my templates, and tell me the status of my recent videos."
            </button>
          </div>
        </div>
      </div>

      <div style="display:flex; flex-direction:column; gap:18px;">
        <div class="card">
          <h2>Live Video Render Jobs (<span id="job-count">0</span>)</h2>
          <div id="jobs-list" class="list">
            <div class="item" style="color:var(--muted);">Loading Studio jobs...</div>
          </div>
        </div>

        <div class="card">
          <h2>Live Script Drafts (<span id="draft-count">0</span>)</h2>
          <div id="drafts-list" class="list">
            <div class="item" style="color:var(--muted);">
              Drafts saved by the voice agent appear here automatically.
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <fish-agent
    id="studio-fish-agent"
    agent-name="FilmFusion Studio Agent"
    greeting="Talk to FilmFusion Studio — research topics, draft scripts, or render 9:16 videos."
    transcript="true"
    text-input="true"
    mic-muting="true"
  ></fish-agent>
  <script src="https://unpkg.com/@fishaudio/agent-widget-embed@1.0.0/dist/index.js" defer></script>

  <script>
    const autoConnected = document.body.dataset.autoConnected === "true";
    const previewCsrf = document.body.dataset.previewCsrf || "";
    const keyInput = document.getElementById("api-key");
    const overrideInput = document.getElementById("override-api-key");
    const autoBanner = document.getElementById("auto-banner");
    const manualKeySection = document.getElementById("manual-key-section");
    const overrideDetails = document.getElementById("override-details");
    const logEl = document.getElementById("event-log");
    const connState = document.getElementById("conn-state");
    const jobsList = document.getElementById("jobs-list");
    const draftsList = document.getElementById("drafts-list");
    const jobCount = document.getElementById("job-count");
    const draftCount = document.getElementById("draft-count");
    const widget = document.getElementById("studio-fish-agent");

    let logLines = [];
    let lastJobsSig = null;
    let lastDraftsSig = null;

    function addLog(msg) {
      const ts = new Date().toLocaleTimeString();
      logLines.unshift(`[${ts}] ${msg}`);
      if (logLines.length > 50) logLines = logLines.slice(0, 50);
      logEl.textContent = logLines.join("\\n");
    }

    function getExplicitKey() {
      const typed = (autoConnected ? overrideInput.value : keyInput.value) || "";
      return (typed || sessionStorage.getItem("vs_preview_key") || "").trim();
    }

    function buildAuthHeaders(extra = {}) {
      const headers = { ...extra };
      const explicitKey = getExplicitKey();
      if (explicitKey) {
        headers["Authorization"] = `Bearer ${explicitKey}`;
      } else if (autoConnected && previewCsrf) {
        headers["X-Preview-CSRF"] = previewCsrf;
      }
      return headers;
    }

    function hasCredentials() {
      return Boolean(getExplicitKey()) || (autoConnected && Boolean(previewCsrf));
    }

    async function expandWidget() {
      if (window.customElements && window.customElements.whenDefined) {
        try {
          await Promise.race([
            window.customElements.whenDefined("fish-agent"),
            new Promise((resolve) => setTimeout(resolve, 2500))
          ]);
        } catch (_) {}
      }
      const fire = () => {
        widget.dispatchEvent(new CustomEvent("fish-agent:expand", { bubbles: true, composed: true }));
        document.dispatchEvent(new CustomEvent("fish-agent:expand"));
      };
      fire();
      requestAnimationFrame(() => setTimeout(fire, 60));
    }

    const saved = sessionStorage.getItem("vs_preview_key");
    if (saved) {
      keyInput.value = saved;
      overrideInput.value = saved;
    }

    if (autoConnected) {
      autoBanner.style.display = "flex";
      manualKeySection.style.display = "none";
      overrideDetails.style.display = "block";
      connState.textContent = "Ready · Local Preview";
      addLog("Auto-connected to local FilmFusion preview tenant. Click 'Start a voice chat' or type below!");
    } else {
      addLog("Paste your vs_... API key and click Connect, then Open Voice Call Widget.");
    }

    widget.sessionTokenProvider = async () => {
      if (!hasCredentials()) {
        addLog("Missing API key — paste your vs_... key first.");
        throw new Error("Paste your FilmFusion API key first");
      }
      addLog("Minting secure LiveKit session token...");
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
      const explicitKey = getExplicitKey();
      const endpoint = explicitKey ? "/v1/fish-agent/session" : "/fish-agent/preview/session";
      const resp = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: buildAuthHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ client_timezone: tz })
      });
      if (!resp.ok) {
        const errText = await resp.text();
        addLog(`Session error (${resp.status}): ${errText}`);
        throw new Error(`Session request failed: ${resp.status}`);
      }
      const token = await resp.json();
      addLog(`Session ready: ${token.session_id}`);
      return token;
    };

    widget.addEventListener("fish-agent:connect", (e) => {
      connState.textContent = "In Live Call";
      addLog(`Connected to voice session ${e.detail?.sessionId || ""}`);
    });
    widget.addEventListener("fish-agent:disconnect", (e) => {
      connState.textContent = autoConnected ? "Ready · Local Preview" : "Ready";
      addLog(`Call ended (${e.detail?.reason || "hangup"})`);
      refreshStudio();
    });
    widget.addEventListener("fish-agent:error", (e) => {
      addLog(`Agent error: ${e.detail?.code || ""} ${e.detail?.message || ""}`);
    });

    function normalizeMediaUrl(rawUrl) {
      if (!rawUrl) return null;
      try {
        const parsed = new URL(rawUrl, window.location.origin);
        if (parsed.origin === window.location.origin) {
          return parsed.pathname + parsed.search;
        }
        return parsed.href;
      } catch (_) {
        return rawUrl;
      }
    }

    async function refreshStudio() {
      if (!hasCredentials()) {
        jobsList.innerHTML =
          '<div class="item" style="color:var(--muted);">Connect your API key to stream live Studio jobs.</div>';
        return;
      }
      try {
        const resp = await fetch("/fish-agent/preview/feed", {
          credentials: "same-origin",
          headers: buildAuthHeaders()
        });
        if (!resp.ok) {
          if (resp.status === 401) addLog("Authentication rejected (401). Check your vs_... key or reload the page.");
          return;
        }
        const feed = await resp.json();
        const jobs = Array.isArray(feed.jobs) ? feed.jobs : [];
        const drafts = Array.isArray(feed.drafts) ? feed.drafts : [];
        jobCount.textContent = String(jobs.length);
        draftCount.textContent = String(drafts.length);

        const nextJobsSig = JSON.stringify(
          jobs.map(j => [j.id, j.status, Math.round((j.progress || 0) * 100), j.error || "", Boolean(j.output_url)])
        );
        if (nextJobsSig !== lastJobsSig) {
          lastJobsSig = nextJobsSig;
          if (jobs.length === 0) {
            jobsList.innerHTML =
              '<div class="item" style="color:var(--muted);">No video jobs yet — ask the voice agent!</div>';
          } else {
            jobsList.innerHTML = jobs.map(j => {
              const mp4 = normalizeMediaUrl(j.output_url);
              const srcAttr = mp4 ? escapeHtml(mp4) : "";
              const idAttr = escapeHtml(j.id);
              const player = mp4
                ? `<video controls preload="metadata" src="${srcAttr}" data-job-video="${idAttr}"></video>`
                : "";
              const pct = Math.round((j.progress || 0) * 100);
              const stLabel = j.status === "running" ? `${j.status} ${pct}%` : j.status;
              const errHtml = j.error
                ? `<div style="color:#fca5a5; font-size:12px; margin-top:4px;">${escapeHtml(j.error)}</div>`
                : "";
              return `
                <div class="item">
                  <div class="item-head">
                    <span>${escapeHtml(j.topic || "Untitled video")}</span>
                    <span class="pill ${escapeHtml(j.status)}">${escapeHtml(stLabel)}</span>
                  </div>
                  <div style="color:var(--muted); font-size:11px; margin-top:4px;">
                    Template: ${escapeHtml(j.template)} · ID: ${escapeHtml(j.id.slice(0, 8))}…
                  </div>
                  ${errHtml}
                  ${player}
                </div>
              `;
            }).join("");
            jobsList.querySelectorAll("video[data-job-video]").forEach(videoEl => {
              videoEl.addEventListener("error", () => {
                lastJobsSig = null;
              }, { once: true });
            });
          }
        }

        const nextDraftsSig = JSON.stringify(
          drafts.map(d => [d.id, d.title || "", d.script || "", d.job_id || ""])
        );
        if (nextDraftsSig !== lastDraftsSig) {
          lastDraftsSig = nextDraftsSig;
          if (drafts.length === 0) {
            draftsList.innerHTML =
              '<div class="item" style="color:var(--muted);">No drafts yet — ask the agent to draft one!</div>';
          } else {
            draftsList.innerHTML = drafts.map(d => {
              const raw = d.script || "";
              const preview = escapeHtml(raw.slice(0, 220)) + (raw.length > 220 ? "…" : "");
              return `
                <div class="item">
                  <div class="item-head">
                    <span>${escapeHtml(d.title || "Untitled draft")}</span>
                    <span class="pill">${d.job_id ? "rendered" : "draft"}</span>
                  </div>
                  <div style="color:var(--muted); font-size:12px; margin-top:6px; white-space:pre-wrap;">
                    ${preview}
                  </div>
                </div>
              `;
            }).join("");
          }
        }
      } catch (err) {
        console.warn(err);
      }
    }

    function escapeHtml(s) {
      return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
    }

    document.getElementById("save-btn").addEventListener("click", () => {
      const k = keyInput.value.trim();
      if (!k) return;
      sessionStorage.setItem("vs_preview_key", k);
      lastJobsSig = null;
      lastDraftsSig = null;
      addLog("API key saved in sessionStorage. Loading live Studio feed...");
      refreshStudio();
    });

    document.getElementById("override-save-btn").addEventListener("click", () => {
      const k = overrideInput.value.trim();
      if (k) {
        sessionStorage.setItem("vs_preview_key", k);
        addLog("Custom tenant API key override applied.");
      } else {
        sessionStorage.removeItem("vs_preview_key");
        addLog("Reverted to automatic local preview tenant.");
      }
      lastJobsSig = null;
      lastDraftsSig = null;
      refreshStudio();
    });

    document.getElementById("open-widget-btn").addEventListener("click", async () => {
      const k = (autoConnected ? overrideInput.value : keyInput.value).trim();
      if (k) sessionStorage.setItem("vs_preview_key", k);
      await expandWidget();
      addLog("Opened Fish Audio Voice Call widget (bottom-right). Click 'Start a voice chat' or type below!");
    });

    document.querySelectorAll(".prompt-chip[data-prompt]").forEach(btn => {
      btn.addEventListener("click", async () => {
        const promptText = btn.getAttribute("data-prompt") || "";
        if (navigator.clipboard && promptText) {
          try { await navigator.clipboard.writeText(promptText); } catch (_) {}
        }
        await expandWidget();
        addLog(`Copied prompt: "${promptText}" — say it aloud or paste it into the widget!`);
      });
    });

    document.getElementById("refresh-btn").addEventListener("click", () => {
      lastJobsSig = null;
      lastDraftsSig = null;
      refreshStudio();
    });

    if (hasCredentials()) {
      refreshStudio();
      expandWidget();
    }
    setInterval(refreshStudio, 3000);
  </script>
</body>
</html>
"""


@router.get("/fish-agent/preview", include_in_schema=False, response_class=HTMLResponse)
def fish_agent_preview_page(request: Request) -> HTMLResponse:
    """Self-contained browser preview UI for talking live to the Fish Audio Studio Agent."""
    auto_key = _load_local_preview_api_key() if _is_direct_loopback(request) else None
    if auto_key:
        nonce, cookie_val = _mint_preview_csrf()
        html = _PREVIEW_HTML_TEMPLATE.replace("__AUTO_CONNECTED__", "true").replace("__PREVIEW_CSRF__", nonce)
        resp = HTMLResponse(html)
        resp.set_cookie(
            key=_PREVIEW_COOKIE_NAME,
            value=cookie_val,
            httponly=True,
            samesite="strict",
            path="/fish-agent/preview",
        )
        return resp
    html = _PREVIEW_HTML_TEMPLATE.replace("__AUTO_CONNECTED__", "false").replace("__PREVIEW_CSRF__", "")
    return HTMLResponse(html)


@router.post("/fish-agent/preview/session", include_in_schema=False)
def fish_agent_preview_session(
    body: VoiceSessionRequest,
    request: Request,
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Loopback-only session token helper for `/fish-agent/preview`."""
    tenant_id = _resolve_preview_tenant(request, db, authorization)
    return create_fish_voice_session(body, tenant_id, db)


@router.get("/fish-agent/preview/feed", include_in_schema=False)
def fish_agent_preview_feed(
    request: Request,
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Loopback-only Studio jobs & drafts feed for `/fish-agent/preview`."""
    tenant_id = _resolve_preview_tenant(request, db, authorization)
    jobs = list_jobs(tenant_id=tenant_id, db=db, limit=6)
    drafts = list_drafts(tenant_id=tenant_id, db=db, limit=5)
    serialized_jobs: list[dict[str, Any]] = []
    for job in jobs:
        payload = jsonable_encoder(job)
        output_url: str | None = None
        if job.status == JobStatus.SUCCEEDED:
            try:
                links = job_files(job.id, tenant_id=tenant_id, db=db)
                output_url = links.files.get("output.mp4")
            except HTTPException:
                output_url = None
        payload["output_url"] = output_url
        serialized_jobs.append(payload)
    return {
        "mode": "override" if (authorization and authorization.startswith("Bearer ")) else "auto",
        "jobs": serialized_jobs,
        "drafts": jsonable_encoder(drafts),
    }
