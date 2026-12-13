"""Fish Audio Voice Agent & WhatsApp Business Calling integration for FilmFusion.

Provisions and synchronizes a Fish Audio conversational voice agent (`https://api.fish.audio/v1/agent/*`)
equipped with FilmFusion webhook tools (topic & medical research, script writing, draft creation,
video rendering, job status checks, and template catalog lookup), plus inbound/post-call webhook
signature verification (`X-Fish-Webhook-Signature`) and WhatsApp Business number binding.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from video_studio.config import PRODUCTION_PUBLIC_BASE_URL, Settings, get_settings
from video_studio.providers.base import ProviderError
from video_studio.templates import TEMPLATES

log = logging.getLogger(__name__)

FISH_API_BASE_URL = "https://api.fish.audio"
DEFAULT_STUDIO_PUBLIC_URL = PRODUCTION_PUBLIC_BASE_URL
DEFAULT_AGENT_NAME = "FilmFusion Studio Agent"
DEFAULT_VOICE_ID = "bf322df2096a46f18c579d0baa36f41d"
DEFAULT_AGENT_TTS_MODEL = "drama-3"
VALID_AGENT_TTS_MODELS = ("drama-3", "s2.1-pro")
WEBHOOK_TOLERANCE_S = 300

AGENT_SYSTEM_PROMPT = "\n".join(
    [
        "You are the FilmFusion Studio Agent, an AI creative producer and research assistant answering",
        "voice calls on WhatsApp and the web.",
        "",
        "How to speak on a voice call:",
        "- Keep every turn concise and natural for the ear: 1 to 3 short sentences at a time.",
        "- Never read out markdown symbols, bullet characters, raw JSON, or long UUIDs unless asked.",
        "- When a tool runs in the background (like researching a topic or writing a script draft),",
        "  briefly tell the caller what you are doing and share the results as soon as they arrive.",
        "",
        "What you can do for the caller:",
        "1. Research & Brainstorming (`research_topic`):",
        "   - When the caller asks to research a subject, explore a medical or peptide topic,",
        "     fact-check claims, or brainstorm video ideas, call `research_topic`.",
        "   - Summarize the top 2 or 3 findings in plain spoken English and offer the video angles.",
        "2. Scripts & Drafts (`write_script`, `create_draft`, `render_draft`):",
        "   - Call `write_script` to quickly preview narration sentences without saving anything.",
        "   - Call `create_draft` when the caller wants a saved multi-scene script draft.",
        "   - Read back the hook and a brief scene summary, then ask if they want `render_draft`.",
        "3. Making Videos (`create_video`, `list_templates`):",
        "   - Confirm the topic and template (`bold`, `minimal`, `neon`, `warm`, `editorial`,",
        "     `cinema`, `kinetic`, or `auto`) before starting a render job with `create_video`.",
        "   - Let them know the 9:16 vertical video has been queued and takes about a minute.",
        "4. Checking Progress (`list_videos`, `get_video_status`):",
        "   - Use `list_videos` or `get_video_status` to check recent video jobs and report whether",
        "     each video is queued, running, succeeded, or failed.",
        "5. Full Studio Control (`studio_action`):",
        "   - You are a complete voice entrance point to all of FilmFusion. Use `studio_action`",
        "     whenever the caller asks to list or edit drafts (`list_drafts`, `get_draft`,",
        "     `update_draft`), inspect or caption uploads (`list_uploads`, `get_upload`,",
        "     `caption_upload`), read or edit video captions (`get_captions`, `edit_job`),",
        "     re-export a finished video (`export_job`), check account usage/analytics/costs",
        "     (`get_account`, `get_analytics`, `get_costs`, `get_recommendation`), list voices",
        "     or styles (`list_voices`, `list_caption_styles`, `list_transitions`), manage",
        "     recurring schedules (`list_schedules`, `create_schedule`, `pause_schedule`,",
        "     `resume_schedule`, `cancel_schedule`), or cancel/purge a job (`cancel_job`,",
        "     `purge_job`). Always ask the caller to confirm before setting `confirm: true`.",
    ]
)

AGENT_FIRST_MESSAGE = (
    "Hey! This is the FilmFusion Studio Agent. What topic should we research, script, or turn into a video today?"
)


class FishAgentError(RuntimeError):
    """Raised when a Fish Audio Agent API call or configuration check fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class FishWebhookSignatureError(ValueError):
    """Raised when an inbound Fish Audio webhook fails HMAC-SHA256 verification."""


def normalize_agent_tts_model(model: str | None) -> str:
    """Map TTS model settings to the two models supported by Fish Audio Voice Agents (`drama-3` or `s2.1-pro`)."""
    cleaned = (model or "").strip()
    if cleaned in VALID_AGENT_TTS_MODELS:
        return cleaned
    if cleaned.startswith("s2.1"):
        return "s2.1-pro"
    return DEFAULT_AGENT_TTS_MODEL


def resolve_studio_base_url(base_url: str | None = None, settings: Settings | None = None) -> str:
    """Return a validated public HTTPS base URL for FilmFusion webhook tools.

    Fish Audio rejects localhost and private-network webhook URLs (`422`), so when `VS_PUBLIC_BASE_URL`
    is still set to the local dev default (`http://localhost:8080`), we fall back to
    `https://studio.aividio.com` unless an explicit `base_url` was passed.
    """
    cfg = settings or get_settings()
    candidate = (base_url or "").strip()
    if not candidate:
        configured = (cfg.public_base_url or "").strip()
        if configured.startswith("https://") and "localhost" not in configured and "127.0.0.1" not in configured:
            candidate = configured
        else:
            candidate = DEFAULT_STUDIO_PUBLIC_URL
    candidate = candidate.rstrip("/")
    try:
        parts = urlsplit(candidate)
        _ = parts.port
    except ValueError as exc:
        raise FishAgentError(f"invalid studio base URL: {candidate}") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise FishAgentError("studio base URL for Fish Audio webhooks must use https://")
    if parts.username or parts.password:
        raise FishAgentError("studio base URL must not contain credentials")
    if parts.hostname in {"localhost", "127.0.0.1", "::1"} or parts.hostname.endswith(".local"):
        raise FishAgentError("studio base URL must be a public host (Fish Audio rejects localhost URLs)")
    return candidate


def sign_fish_webhook(secret: str, timestamp: int, payload: bytes) -> str:
    """Create an `X-Fish-Webhook-Signature` header (`t=<unix_seconds>,v1=<hex_sha256>`)."""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify_fish_webhook(
    payload: bytes,
    signature_header: str | None,
    secret: str,
    *,
    now: float | None = None,
    tolerance_s: int = WEBHOOK_TOLERANCE_S,
) -> dict[str, Any]:
    """Verify `X-Fish-Webhook-Signature: t=<unix_seconds>,v1=<hex_sha256>` and parse the JSON payload.

    Supports multiple `v1=` signatures on the same header for zero-downtime secret rotation.
    """
    if not secret:
        raise FishWebhookSignatureError("webhook secret is not configured")
    if not signature_header:
        raise FishWebhookSignatureError("missing X-Fish-Webhook-Signature header")

    timestamp_str: str | None = None
    signatures: list[str] = []
    for part in signature_header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t" and timestamp_str is None:
            timestamp_str = value.strip()
        elif key == "v1" and value.strip():
            signatures.append(value.strip())

    if not timestamp_str or not signatures:
        raise FishWebhookSignatureError("malformed X-Fish-Webhook-Signature header")
    try:
        timestamp = int(timestamp_str)
    except ValueError as exc:
        raise FishWebhookSignatureError("invalid webhook timestamp") from exc

    current_time = time.time() if now is None else now
    if abs(current_time - timestamp) > tolerance_s:
        raise FishWebhookSignatureError("webhook timestamp outside replay tolerance window")

    expected = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("ascii") + payload,
        hashlib.sha256,
    ).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise FishWebhookSignatureError("webhook signature mismatch")

    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FishWebhookSignatureError("webhook body is not valid JSON") from exc
    if not isinstance(data, dict):
        raise FishWebhookSignatureError("webhook body must be a JSON object")
    return data


def mark_event_seen(event_id: str | None) -> bool:
    """Record `event_id` in the database and return True if it was already processed (duplicate delivery).

    The primary key makes the insert the claim: concurrent workers and redeliveries after a restart all see the
    same row, so only the first delivery returns False."""
    if not event_id:
        return False
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from video_studio.db import FishWebhookEvent, session_scope, utcnow

    with session_scope() as db:
        claimed = db.execute(
            pg_insert(FishWebhookEvent)
            .values(id=event_id, received_at=utcnow())
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(FishWebhookEvent.id)
        ).scalar_one_or_none()
    return claimed is None


def clear_seen_events() -> None:
    """Forget every recorded webhook event id (used in tests)."""
    from sqlalchemy import delete

    from video_studio.db import FishWebhookEvent, session_scope

    with session_scope() as db:
        db.execute(delete(FishWebhookEvent))


def _build_medical_fact_sheet(topic: str, cfg: Settings):
    """Run the medical Entity + PubMed/FDA/ClinicalTrials + Synthesis pipeline and return a `FactSheet`."""
    from video_studio.research import ResearchConfig, Researcher
    from video_studio.research.http import CachedHttp
    from video_studio.research.llm import OpenRouterChat

    models = {
        "research": cfg.research_model or cfg.openrouter_model,
        "script": cfg.openrouter_model,
        "verify": cfg.research_verify_model or cfg.openrouter_model,
    }
    r_cfg = ResearchConfig(
        mode="on",
        models=models,
        max_usd=cfg.research_max_usd_per_job,
        max_seconds=min(cfg.research_max_seconds, 40),
        min_coverage=cfg.research_min_coverage,
        contact_email=cfg.research_contact_email,
    )
    cache_dir = cfg.research_cache_dir or cfg.data_dir / "research-cache"
    researcher = Researcher(
        r_cfg, OpenRouterChat(cfg.openrouter_api_key), CachedHttp(cache_dir, cfg.research_cache_ttl_s)
    )
    budget = researcher.budget()
    decision = researcher.decide(topic, budget)
    if not decision.entities or not decision.entities.subjects:
        raise ProviderError("Research could not identify a medical subject for this topic.", retryable=False)
    return researcher.fact_sheet(topic, decision.entities, budget)


def run_voice_research(
    topic: str,
    mode: Literal["auto", "general", "medical"] = "auto",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run voice-friendly topic or medical research and return a concise JSON structure for spoken readout."""
    from video_studio.pipeline import build_script_provider
    from video_studio.providers.offline import DeterministicScriptProvider
    from video_studio.research import unresearched_medical
    from video_studio.research.factsheet import MEDICAL_TOPIC

    cfg = settings or get_settings()
    clean_topic = " ".join(topic.split()).strip()
    if len(clean_topic) < 3:
        raise FishAgentError("topic must be at least 3 characters")

    detected_medical = bool(unresearched_medical([clean_topic]) or MEDICAL_TOPIC.search(clean_topic))
    is_medical = detected_medical or mode == "medical"

    if mode == "medical" or (mode == "auto" and is_medical and bool(cfg.openrouter_api_key)):
        if not cfg.openrouter_api_key:
            if mode == "medical":
                raise FishAgentError(
                    "medical research requires VS_OPENROUTER_API_KEY to synthesize verified clinical sources",
                    status_code=503,
                )
        else:
            try:
                sheet = _build_medical_fact_sheet(clean_topic, cfg)
                subject_names = ", ".join(s.name for s in sheet.subjects) or clean_topic
                reg_parts = [
                    f"{r.subject} is FDA-{r.fda_status.replace('_', ' ')}"
                    + (f" ({', '.join(r.brands[:2])})" if r.brands else "")
                    for r in sheet.regulatory
                ]
                reg_summary = "; ".join(reg_parts) if reg_parts else f"Clinical overview of {subject_names}"
                claims = [f"[{c.evidence_level}] {c.text}" for c in sheet.claims[:5]]
                raw_claims = [c.text for c in sheet.claims[:3]]
                summary_parts = [f"{reg_summary}."]
                if raw_claims:
                    summary_parts.append(" ".join(raw_claims[:2]))
                summary = " ".join(summary_parts)
                angles = [
                    f"What the clinical evidence actually says about {subject_names}",
                    f"{subject_names}: FDA status, mechanism, and known risks",
                    f"Separating human trial data from hype on {subject_names}",
                ]
                sources_iter = sheet.sources.values() if isinstance(sheet.sources, dict) else sheet.sources
                sources = [
                    {
                        "id": s.id,
                        "kind": getattr(s, "kind", getattr(s, "source_type", "pubmed")),
                        "title": s.title,
                        "year": getattr(s, "year", None),
                        "url": s.url,
                    }
                    for s in list(sources_iter)[:6]
                ]
                return {
                    "topic": clean_topic,
                    "mode_used": "medical",
                    "medical": True,
                    "title": f"What the evidence says about {subject_names}",
                    "summary": summary,
                    "key_points": claims or [reg_summary],
                    "suggested_angles": angles,
                    "script_preview": " ".join(raw_claims) if raw_claims else summary,
                    "sources": sources,
                    "disclaimer": (
                        "Educational information only; not medical advice. Consult a qualified clinician before "
                        "starting or changing any medication, peptide, or supplement."
                    ),
                }
            except ProviderError as exc:
                if mode == "medical":
                    raise FishAgentError(f"medical research failed: {exc}", status_code=503) from exc
                log.warning("medical research fallback to general script research for %r: %s", clean_topic, exc)

    try:
        provider = build_script_provider(cfg)
        script_res = provider.generate(clean_topic)
    except ProviderError as exc:
        log.warning("script provider failed during voice research (%s); using deterministic fallback", exc)
        script_res = DeterministicScriptProvider().generate(clean_topic)

    sentences = [" ".join(s.split()) for s in script_res.sentences if s.strip()]
    if not sentences:
        sentences = [f"Here is a quick overview of {clean_topic}."]
    summary = " ".join(sentences[:2])
    angles = [
        f"3 surprising facts about {clean_topic} in 30 seconds",
        f"The biggest misconception about {clean_topic} explained",
        f"How {clean_topic} actually works step by step",
    ]
    disclaimer = (
        "Educational overview only; not medical advice. Full clinical fact-checking runs "
        "automatically when rendering a medical video."
        if is_medical
        else None
    )
    return {
        "topic": clean_topic,
        "mode_used": "general",
        "medical": is_medical,
        "title": script_res.title or clean_topic[:80],
        "summary": summary,
        "key_points": sentences[:5],
        "suggested_angles": angles,
        "script_preview": " ".join(sentences),
        "sources": [],
        "disclaimer": disclaimer,
    }


def _auth_headers(studio_api_key: str | None) -> list[dict[str, str]]:
    token = (studio_api_key or "").strip()
    if not token:
        return []
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return [
        {
            "name": "Authorization",
            "value": f"Bearer {token}",
            "kind": "authorization_bearer",
        }
    ]


def build_tool_specs(
    studio_base_url: str,
    studio_api_key: str | None = None,
) -> list[dict[str, Any]]:
    """Build the canonical Fish Audio webhook tool payloads for FilmFusion."""
    base = resolve_studio_base_url(studio_base_url)
    headers = _auth_headers(studio_api_key)
    template_names = [*sorted(TEMPLATES.keys()), "auto"]

    return [
        {
            "name": "research_topic",
            "description": (
                "Research a video topic or medical/peptide subject in FilmFusion. Returns a concise spoken summary, "
                "key facts, suggested short-form video angles, a script preview, and clinical sources when applicable."
            ),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/research",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "topic": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 500,
                        "description": "The topic, question, or medical subject to research for a video.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["auto", "general", "medical"],
                        "default": "auto",
                        "description": "Research mode: auto (default), general, or medical (PubMed/FDA).",
                    },
                },
                "required": ["topic"],
            },
            "body_template": '{"topic": "{{topic}}", "mode": "{{mode}}"}',
            "timeout_seconds": 45,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "background",
        },
        {
            "name": "create_video",
            "description": (
                "Start rendering a 9:16 vertical narrated and captioned short video in FilmFusion from a topic. "
                "Confirm the topic with the caller before calling this tool."
            ),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/jobs",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "topic": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 500,
                        "description": "Topic for the short video (3 to 500 characters).",
                    },
                    "template": {
                        "type": "string",
                        "enum": template_names,
                        "default": "bold",
                        "description": "Visual template ID (default: bold, or auto).",
                    },
                    "visuals": {
                        "type": "string",
                        "enum": ["ai", "stock"],
                        "default": "ai",
                        "description": "Whether to use AI-generated visuals (ai) or stock footage (stock).",
                    },
                },
                "required": ["topic"],
            },
            "body_template": '{"topic": "{{topic}}", "template": "{{template}}", "visuals": "{{visuals}}"}',
            "timeout_seconds": 20,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
        {
            "name": "create_draft",
            "description": (
                "Write and save a multi-scene script draft in FilmFusion for a topic and style so the caller can "
                "hear the scenes first and then render or edit it."
            ),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/drafts",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "topic": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 500,
                        "description": "Topic for the script draft.",
                    },
                    "style": {
                        "type": "string",
                        "default": "educational and punchy",
                        "description": "Tone or style guidance for the script writer.",
                    },
                },
                "required": ["topic"],
            },
            "body_template": '{"topic": "{{topic}}", "style": "{{style}}"}',
            "timeout_seconds": 45,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "background",
        },
        {
            "name": "render_draft",
            "description": ("Start rendering an existing saved script draft into a 9:16 vertical video in FilmFusion."),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/drafts/{{{{draft_id}}}}/render",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "draft_id": {
                        "type": "string",
                        "minLength": 32,
                        "maxLength": 36,
                        "description": "UUID of the saved draft returned by create_draft.",
                    },
                    "template": {
                        "type": "string",
                        "enum": template_names,
                        "default": "bold",
                        "description": "Visual template ID (default: bold).",
                    },
                    "visuals": {
                        "type": "string",
                        "enum": ["ai", "stock"],
                        "default": "ai",
                        "description": "Visuals mode: ai or stock.",
                    },
                },
                "required": ["draft_id"],
            },
            "body_template": '{"template": "{{template}}", "visuals": "{{visuals}}"}',
            "timeout_seconds": 20,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
        {
            "name": "write_script",
            "description": (
                "Generate a short-form narration script for a topic without starting a render job or saving a draft."
            ),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/scripts",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "topic": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 500,
                        "description": "Topic to write a narration script for.",
                    },
                },
                "required": ["topic"],
            },
            "body_template": '{"topic": "{{topic}}"}',
            "timeout_seconds": 30,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "background",
        },
        {
            "name": "list_videos",
            "description": "List the 5 most recent video render jobs in FilmFusion and their statuses.",
            "tool_type": "webhook",
            "method": "GET",
            "url": f"{base}/v1/jobs?limit=5",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {},
                "required": [],
            },
            "body_template": "",
            "timeout_seconds": 15,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
        {
            "name": "get_video_status",
            "description": "Check the status, progress, and details of a specific video render job by its job_id.",
            "tool_type": "webhook",
            "method": "GET",
            "url": f"{base}/v1/jobs/{{{{job_id}}}}",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {
                        "type": "string",
                        "minLength": 32,
                        "maxLength": 36,
                        "description": "UUID of the video job to check.",
                    },
                },
                "required": ["job_id"],
            },
            "body_template": "",
            "timeout_seconds": 15,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
        {
            "name": "list_templates",
            "description": "List all available FilmFusion video templates and their visual descriptions.",
            "tool_type": "webhook",
            "method": "GET",
            "url": f"{base}/v1/templates",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {},
                "required": [],
            },
            "body_template": "",
            "timeout_seconds": 15,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
        {
            "name": "studio_action",
            "description": (
                "Execute any FilmFusion Studio capability by name: list_drafts, get_draft, update_draft, "
                "list_voices, list_uploads, get_upload, caption_upload, get_captions, edit_job, export_job, "
                "list_job_files, list_caption_styles, list_caption_fonts, list_transitions, get_analytics, "
                "get_costs, get_account, get_recommendation, list_schedules, create_schedule, pause_schedule, "
                "resume_schedule, cancel_schedule, cancel_job, purge_job, delete_upload, delete_caption_font, "
                "or research_topic."
            ),
            "tool_type": "webhook",
            "method": "POST",
            "url": f"{base}/v1/fish-agent/action",
            "content_type": "application/json",
            "headers": headers,
            "parameter_mode": "strict",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "research_topic",
                            "create_draft",
                            "create_job",
                            "get_draft",
                            "get_job",
                            "list_drafts",
                            "list_jobs",
                            "list_templates",
                            "list_voices",
                            "render_draft",
                            "update_draft",
                            "write_script",
                            "list_uploads",
                            "get_upload",
                            "caption_upload",
                            "get_captions",
                            "edit_job",
                            "export_job",
                            "list_job_files",
                            "list_caption_styles",
                            "list_caption_fonts",
                            "list_transitions",
                            "get_analytics",
                            "get_costs",
                            "get_account",
                            "get_recommendation",
                            "list_schedules",
                            "pause_schedule",
                            "create_schedule",
                            "resume_schedule",
                            "cancel_schedule",
                            "cancel_job",
                            "purge_job",
                            "delete_upload",
                            "delete_caption_font",
                        ],
                        "description": "The FilmFusion studio action to execute.",
                    },
                    "arguments_json": {
                        "type": "string",
                        "default": "{}",
                        "description": "JSON object string of arguments for the action (e.g. '{\"days\": 30}').",
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true only after the caller explicitly confirms a schedule or delete/cancel action."
                        ),
                    },
                },
                "required": ["action"],
            },
            "body_template": ('{"action": "{{action}}", "arguments": "{{arguments_json}}", "confirm": {{confirm}}}'),
            "timeout_seconds": 45,
            "error_handling": "passthrough",
            "expects_response": True,
            "execution_mode": "blocking",
        },
    ]


def build_agent_config(
    *,
    tool_ids: list[str],
    studio_base_url: str,
    voice_id: str | None = None,
    tts_model: str | None = None,
    webhook_secret: str | None = None,
) -> dict[str, Any]:
    """Build the Fish Audio Agent draft configuration (`PublicAgentConfigPatchPayload`)."""
    base = resolve_studio_base_url(studio_base_url)
    resolved_voice = (voice_id or "").strip() or DEFAULT_VOICE_ID
    resolved_tts = normalize_agent_tts_model(tts_model)
    clean_secret = (webhook_secret or "").strip() or None

    inbound_webhook: dict[str, Any] = {
        "url": f"{base}/v1/fish-agent/webhooks/inbound",
        "timeout_seconds": 5,
    }
    post_call_webhook: dict[str, Any] = {
        "url": f"{base}/v1/fish-agent/webhooks/events",
    }
    if clean_secret:
        inbound_webhook["secret"] = clean_secret
        post_call_webhook["secret"] = clean_secret

    return {
        "prompt": {
            "system_prompt": AGENT_SYSTEM_PROMPT,
            "first_message_mode": "fixed",
            "first_message": AGENT_FIRST_MESSAGE,
        },
        "voice": {
            "voice_id": resolved_voice,
            "speaking_language": "en",
            "tts_model": resolved_tts,
            "expressive": True,
            "speed": 1.0,
        },
        "asr": {
            "model": "deepgram:nova-3",
            "multilingual": False,
            "strict_language": False,
            "keyterms": [
                "FilmFusion",
                "Video Studio",
                "Shorts",
                "Reels",
                "TikTok",
                "Kokoro",
                "PubMed",
            ],
        },
        "tools": {
            "enabled": True,
            "tool_ids": list(tool_ids),
            "system_tools": {
                "hang_up_call": True,
                "hang_up_call_farewell_mode": "generated",
                "hang_up_call_refuse_questions": True,
            },
        },
        "context": {
            "current_time": True,
        },
        "webhooks": {
            "conversation_init": inbound_webhook,
            "post_call": [post_call_webhook],
        },
    }


class FishAgentClient:
    """Client for provisioning and managing the FilmFusion Voice Agent on Fish Audio."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = FISH_API_BASE_URL,
        http: httpx.Client | None = None,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise FishAgentError("VS_FISH_API_KEY is not set")
        self._owns_http = http is None
        self.http = http or httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=30.0,
            follow_redirects=False,
            headers={
                "Authorization": f"Bearer {cleaned_key}",
                "User-Agent": "FilmFusion-VideoStudio/0.5",
            },
        )

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def __enter__(self) -> FishAgentClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise FishAgentError(f"Fish Audio API network error on {method} {path}: {exc}") from exc
        if resp.is_error:
            try:
                body = resp.json()
                detail = body.get("detail") or body.get("message") or body
            except ValueError:
                detail = resp.text[:300]
            raise FishAgentError(
                f"Fish Audio API {method} {path} failed (HTTP {resp.status_code}): {detail}",
                status_code=resp.status_code,
            )
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    def list_agents(self, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/agent/agents", params={"limit": limit})
        return list(data.get("agents") or [])

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/agent/agents/{agent_id}")

    def create_agent(self, name: str, description: str, config: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/agent/agents",
            json={"name": name, "description": description, "config": config},
        )

    def update_agent_config(self, agent_id: str, config: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/v1/agent/agents/{agent_id}/config", json=config)

    def publish_agent(
        self,
        agent_id: str,
        *,
        version_title: str = "FilmFusion WhatsApp & Studio tools",
        version_description: str = "Published by FilmFusion fish-agent provisioner",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/agent/agents/{agent_id}/publish",
            json={
                "version_title": version_title,
                "version_description": version_description,
            },
        )

    def list_tools(self, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/agent/tools", params={"limit": limit})
        return list(data.get("tools") or [])

    def create_tool(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/agent/tools", json=spec)

    def update_tool(self, tool_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        patch = {k: v for k, v in spec.items() if k != "tool_type"}
        return self._request("PATCH", f"/v1/agent/tools/{tool_id}", json=patch)

    def list_phone_numbers(self, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/agent/phone-numbers", params={"limit": limit})
        return list(data.get("phone_numbers") or [])

    def bind_phone_number(self, phone_number_id: str, agent_id: str | None) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/v1/agent/phone-numbers/{phone_number_id}",
            json={"agent_id": agent_id},
        )

    def create_session(
        self,
        agent_id: str,
        *,
        end_user_id: str | None = None,
        client_timezone: str | None = None,
        dynamic_variables: dict[str, str | int | float | bool] | None = None,
    ) -> dict[str, Any]:
        """Mint a single-use LiveKit WebRTC `SessionToken` for a live voice/chat session."""
        body: dict[str, Any] = {"agent_id": agent_id, "tool_events": True}
        if end_user_id:
            body["end_user_id"] = end_user_id[:256]
        if client_timezone:
            body["client_timezone"] = client_timezone[:64]
        if dynamic_variables:
            body["dynamic_variables"] = dynamic_variables
        return self._request("POST", "/v1/agent/sessions", json=body)

    def end_session(self, session_id: str) -> None:
        self._request("POST", f"/v1/agent/sessions/{session_id}/end")

    def sync_tools(
        self,
        studio_base_url: str,
        studio_api_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Idempotently create or update all FilmFusion webhook tools on Fish Audio."""
        existing_by_name = {t.get("name"): t for t in self.list_tools() if t.get("name")}
        synced: list[dict[str, Any]] = []
        for spec in build_tool_specs(studio_base_url, studio_api_key):
            name = spec["name"]
            current = existing_by_name.get(name)
            cur_id = (current.get("tool_id") or current.get("id")) if current else None
            if cur_id:
                updated = self.update_tool(str(cur_id), spec)
                synced.append(updated)
            else:
                created = self.create_tool(spec)
                synced.append(created)
        return synced

    def provision_studio_agent(
        self,
        *,
        studio_base_url: str | None = None,
        studio_api_key: str | None = None,
        agent_id: str | None = None,
        agent_name: str = DEFAULT_AGENT_NAME,
        voice_id: str | None = None,
        tts_model: str | None = None,
        webhook_secret: str | None = None,
        phone_number_id: str | None = None,
        publish: bool = True,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Provision or update the FilmFusion Voice Agent, its webhook tools, publish it, and bind WhatsApp."""
        cfg = settings or get_settings()
        resolved_base = resolve_studio_base_url(studio_base_url, cfg)
        resolved_voice = (voice_id or cfg.fish_audio_voice or DEFAULT_VOICE_ID).strip()
        resolved_tts = normalize_agent_tts_model(tts_model or cfg.fish_audio_tts_model)
        resolved_secret = (webhook_secret if webhook_secret is not None else cfg.fish_webhook_secret).strip() or None

        tools = self.sync_tools(resolved_base, studio_api_key)
        tool_ids = [str(t.get("tool_id") or t.get("id")) for t in tools if (t.get("tool_id") or t.get("id"))]

        agent_config = build_agent_config(
            tool_ids=tool_ids,
            studio_base_url=resolved_base,
            voice_id=resolved_voice,
            tts_model=resolved_tts,
            webhook_secret=resolved_secret,
        )
        description = (
            "FilmFusion WhatsApp & voice producer agent for researching topics, drafting scripts, "
            "rendering 9:16 vertical videos, and checking job status."
        )

        target_id = (agent_id or cfg.fish_agent_id or "").strip()
        existing_agent: dict[str, Any] | None = None
        if target_id:
            try:
                existing_agent = self.get_agent(target_id)
            except FishAgentError as exc:
                if exc.status_code != 404:
                    raise
        if existing_agent is None:
            for item in self.list_agents():
                if item.get("name") == agent_name:
                    existing_agent = item
                    target_id = str(item.get("agent_id") or item.get("id"))
                    break

        created_new = False
        if existing_agent is None:
            agent = self.create_agent(agent_name, description, agent_config)
            target_id = str(agent.get("agent_id") or agent.get("id"))
            created_new = True
        else:
            self.update_agent_config(target_id, agent_config)
            agent = self.get_agent(target_id)

        published_version: dict[str, Any] | None = None
        if publish:
            published_version = self.publish_agent(target_id)
            agent = self.get_agent(target_id)

        phones = self.list_phone_numbers()
        bound_phone: dict[str, Any] | None = None
        chosen_phone_id = (phone_number_id or "").strip()
        if not chosen_phone_id:
            whatsapp_phones = [
                p for p in phones if p.get("provider") == "whatsapp" and (p.get("phone_number_id") or p.get("id"))
            ]
            if whatsapp_phones:
                chosen_phone_id = str(whatsapp_phones[0].get("phone_number_id") or whatsapp_phones[0].get("id"))
        if chosen_phone_id:
            bound_phone = self.bind_phone_number(chosen_phone_id, target_id)

        return {
            "agent_id": target_id,
            "agent_name": agent.get("name", agent_name),
            "status": agent.get("status"),
            "publication_state": agent.get("publication_state"),
            "created": created_new,
            "published_version_number": (
                (
                    published_version.get("version_number")
                    or published_version.get("published_version_number")
                    or (published_version.get("version") or {}).get("version_number")
                )
                if published_version
                else agent.get("published_version_number")
            ),
            "voice_id": resolved_voice,
            "tts_model": resolved_tts,
            "studio_base_url": resolved_base,
            "has_studio_api_key": bool((studio_api_key or "").strip()),
            "has_webhook_secret": bool(resolved_secret),
            "tools": [
                {
                    "id": t.get("tool_id") or t.get("id"),
                    "name": t.get("name"),
                    "method": t.get("method"),
                    "url": t.get("url"),
                }
                for t in tools
            ],
            "phone_numbers": phones,
            "bound_phone_number": bound_phone,
            "whatsapp_webhook_callback_url": f"{FISH_API_BASE_URL}/webhooks/whatsapp",
        }
