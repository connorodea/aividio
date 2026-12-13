"""Automation connectors for Zapier, Make, and n8n (task 09-003).

Provides schema-validated connector descriptors, a tenant-isolated SQLite WAL REST-hook
subscription and deduplication store, outbound DNS-pinned signed webhook dispatch, and
runtime adapters for n8n, Make, and Zapier workflows.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from video_studio import templates, voices, webhooks
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError

DEFAULT_BASE_URL = "https://studio.example.com"
DEFAULT_TOLERANCE_S = 300
DEFAULT_TIMEOUT_S = 10.0
MAX_URL_LENGTH = 2048

SIGNATURE_HEADER = "X-VS-Signature"
DELIVERY_HEADER = "X-VS-Delivery"
EVENT_HEADER = "X-VS-Event"
IDEMPOTENCY_HEADER = "Idempotency-Key"

SUPPORTED_CONNECTORS: tuple[str, ...] = ("zapier", "make", "n8n")
SUPPORTED_EVENTS: tuple[str, ...] = ("job.succeeded", "job.failed", "job.canceled")

_EVENT_ALIASES: dict[str, str] = {
    "job.succeeded": "job.succeeded",
    "job.failed": "job.failed",
    "job.canceled": "job.canceled",
    "job.cancelled": "job.canceled",
}

_EVENT_LABELS: dict[str, str] = {
    "job.succeeded": "Job Succeeded",
    "job.failed": "Job Failed",
    "job.canceled": "Job Canceled",
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_AUTH_KV_RE = re.compile(
    r"(?i)\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|webhook[_-]?secret|hook[_-]?token|secret[_-]?token|zap[_-]?token|token|secret)"
    r"(\s*[=:]\s*[\"']?)([^\"'\s,&}\]]+)"
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+:[^/\s@]+)@")
_WHSEC_RE = re.compile(r"\bwhsec_[A-Za-z0-9_-]+\b")
_API_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9]{6,}|github_pat_[A-Za-z0-9_]{6,}|"
    r"AKIA[0-9A-Z]{12,}|vs_[A-Za-z0-9_-]{6,})\b"
)


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def scrub_secrets(text: str) -> str:
    """Redact bearer credentials, signing secrets, URL credentials, and API tokens from strings."""
    if not text:
        return ""
    cleaned = _URL_CRED_RE.sub(r"\1[REDACTED]@", str(text))
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _WHSEC_RE.sub("whsec_[REDACTED]", cleaned)
    cleaned = _API_PREFIX_RE.sub("[REDACTED]", cleaned)
    cleaned = _AUTH_KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned


class AutomationConnectorError(ValueError):
    """Base validation or runtime error for automation connectors."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        if status_code is not None:
            self.status_code = status_code
        super().__init__(scrub_secrets(message))


class AutomationConnectorNotFoundError(AutomationConnectorError):
    """Raised when a subscription, secret, delivery log, or replay record is missing or cross-tenant."""

    status_code: int = 404


class WebhookSignatureError(AutomationConnectorError):
    """Raised when an inbound webhook signature is missing, malformed, mismatched, or replayed."""

    status_code: int = 401


class ConnectorTargetError(AutomationConnectorError):
    """Raised when a webhook target or connector API URL violates HTTPS/SSRF/redirect rules."""

    status_code: int = 422


def validate_tenant_id(tenant_id: str) -> str:
    """Enforce a safe, non-empty tenant identifier free of path traversal and control bytes."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise AutomationConnectorError("tenant_id must be a non-empty string")
    if (
        tenant_id.strip() != tenant_id
        or any(ch.isspace() for ch in tenant_id)
        or ".." in tenant_id
        or "/" in tenant_id
        or "\\" in tenant_id
        or "\x00" in tenant_id
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in tenant_id)
        or len(tenant_id) > 128
    ):
        raise AutomationConnectorError("invalid tenant_id")
    return tenant_id


def _validate_resource_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise AutomationConnectorError(f"invalid {field_name}")
    return value


def _validate_connector(connector: str) -> str:
    if not isinstance(connector, str) or connector not in SUPPORTED_CONNECTORS:
        allowed = ", ".join(SUPPORTED_CONNECTORS)
        raise AutomationConnectorError(f"unsupported connector; choose one of {allowed}")
    return connector


def _normalize_event(event: str) -> str:
    if not isinstance(event, str):
        raise AutomationConnectorError("event must be a string")
    canonical = _EVENT_ALIASES.get(event.strip())
    if canonical is None:
        allowed = ", ".join(SUPPORTED_EVENTS)
        raise AutomationConnectorError(f"unsupported event; choose from {allowed}")
    return canonical


def _normalize_events(events: Sequence[str]) -> list[str]:
    if isinstance(events, (str, bytes)) or not events:
        raise AutomationConnectorError("events must be a non-empty sequence of job events")
    seen: list[str] = []
    for raw in events:
        canonical = _normalize_event(raw)
        if canonical not in seen:
            seen.append(canonical)
    if not seen:
        raise AutomationConnectorError("events must be non-empty")
    return seen


def sanitize_target_url(url: str) -> str:
    """Strip credentials, query parameters, and fragments before persisting or displaying a URL."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[invalid-url]"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]"
    else:
        netloc = host
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not (parts.scheme == "https" and port == 443):
        netloc = f"{netloc}:{port}"
    return urlunsplit((parts.scheme or "https", netloc, parts.path or "/", "", ""))


def _validate_https_url_shape(url: str, *, label: str = "target_url") -> str:
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_URL_LENGTH:
        raise ConnectorTargetError(f"{label} must be an https URL up to {MAX_URL_LENGTH} characters")
    cleaned = url.strip()
    problem = webhooks.url_shape_problem(cleaned)
    if problem is not None:
        raise ConnectorTargetError(problem.replace("webhook_url", label))
    return cleaned


def _validate_base_url(base_url: str) -> str:
    checked = _validate_https_url_shape(base_url, label="base_url")
    parts = urlsplit(checked)
    if parts.query or parts.fragment:
        raise ConnectorTargetError("base_url must not contain query parameters or fragments")
    return checked.rstrip("/")


def _validate_public_target_url(url: str, *, label: str = "target_url") -> tuple[str, list[str]]:
    checked = _validate_https_url_shape(url, label=label)
    parts = urlsplit(checked)
    assert parts.hostname is not None
    try:
        ips = netguard.public_addresses(parts.hostname, parts.port or 443)
    except ProviderError as exc:
        reason = (
            f"{label} host cannot be resolved"
            if exc.retryable
            else f"{label} must resolve exclusively to public addresses"
        )
        raise ConnectorTargetError(reason) from exc
    return checked, ips


def canonical_voices(voices_list: Sequence[voices.Voice | str] | None = None) -> list[voices.Voice]:
    """Resolve deterministic Kokoro Voice entries from templates or caller-provided voice specs."""
    if voices_list is None:
        seed_ids = sorted({t.voice for t in templates.TEMPLATES.values() if t.voice})
        resolved = [v for vid in seed_ids if (v := voices.parse_voice_id(vid)) is not None]
        return sorted(resolved, key=lambda item: item.id)

    by_id: dict[str, voices.Voice] = {}
    for item in voices_list:
        if isinstance(item, voices.Voice):
            by_id[item.id] = item
        elif isinstance(item, str):
            parsed = voices.parse_voice_id(item)
            if parsed is None:
                raise AutomationConnectorError(f"invalid Kokoro voice id: {item!r}")
            by_id[parsed.id] = parsed
        else:
            raise AutomationConnectorError("voices_list entries must be Voice objects or voice id strings")
    if not by_id:
        raise AutomationConnectorError("voices_list must contain at least one valid voice")
    return [by_id[k] for k in sorted(by_id)]


# ---------------------------------------------------------------------------
# Webhook Signature Verification
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    secret: str,
    signature_header: str | None,
    body: bytes | str,
    *,
    now_ts: int | float | None = None,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
) -> int:
    """Verify an X-VS-Signature header compatible 1:1 with video_studio.webhooks.sign."""
    if not isinstance(secret, str) or not secret:
        raise WebhookSignatureError("missing webhook signing secret")
    if not isinstance(signature_header, str) or not signature_header.strip():
        raise WebhookSignatureError("missing X-VS-Signature header")
    if tolerance_s < 0:
        raise WebhookSignatureError("invalid replay tolerance")

    fields: dict[str, str] = {}
    for segment in signature_header.split(","):
        part = segment.strip()
        if "=" not in part:
            raise WebhookSignatureError("malformed X-VS-Signature header")
        key, val = part.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or not val or key in fields:
            raise WebhookSignatureError("malformed X-VS-Signature header")
        fields[key] = val

    raw_ts = fields.get("t")
    sig_v1 = fields.get("v1")
    if raw_ts is None or sig_v1 is None or not _HEX_SHA256_RE.match(sig_v1):
        raise WebhookSignatureError("malformed X-VS-Signature header")

    try:
        parsed_ts = int(raw_ts)
    except ValueError as exc:
        raise WebhookSignatureError("non-integer timestamp in X-VS-Signature") from exc
    if parsed_ts <= 0 or str(parsed_ts) != raw_ts:
        raise WebhookSignatureError("invalid timestamp in X-VS-Signature")

    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    expected_header = webhooks.sign(secret, parsed_ts, raw_body)
    expected_mac = expected_header.split(",v1=", 1)[1]
    if not hmac.compare_digest(sig_v1.lower(), expected_mac.lower()):
        raise WebhookSignatureError("webhook signature mismatch")

    reference_ts = int(time.time()) if now_ts is None else int(now_ts)
    if abs(reference_ts - parsed_ts) > tolerance_s:
        raise WebhookSignatureError("webhook timestamp outside replay window")

    return parsed_ts


def _header_ci(headers: Mapping[str, str], target_name: str) -> str | None:
    lowered = target_name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


# ---------------------------------------------------------------------------
# Connector Descriptor Builders & Structural Validator
# ---------------------------------------------------------------------------


def _sorted_templates() -> list[templates.Template]:
    return [templates.TEMPLATES[k] for k in sorted(templates.TEMPLATES)]


def build_n8n_node_package(
    base_url: str = DEFAULT_BASE_URL,
    *,
    voices_list: Sequence[voices.Voice | str] | None = None,
    voices: Sequence[voices.Voice | str] | None = None,
) -> dict[str, Any]:
    """Generate schema-valid n8n community node package artifacts for Video Studio."""
    base = _validate_base_url(base_url)
    resolved_voices = canonical_voices(voices_list if voices_list is not None else voices)
    sorted_tpls = _sorted_templates()

    template_options = [{"name": tpl.name, "value": tpl.id, "description": tpl.description} for tpl in sorted_tpls]
    voice_options = [
        {
            "name": f"{v.name} ({v.language_name}, {v.gender})",
            "value": v.id,
            "description": f"{v.language_name} ({v.language}) {v.gender} narration voice",
        }
        for v in resolved_voices
    ]
    event_options = [{"name": _EVENT_LABELS[ev], "value": ev} for ev in SUPPORTED_EVENTS]

    return {
        "package.json": {
            "name": "n8n-nodes-video-studio",
            "version": "1.0.0",
            "description": "n8n community nodes for Video Studio job creation and signed REST-hook triggers",
            "license": "MIT",
            "keywords": ["n8n-community-node-package", "video-studio", "automation", "video"],
            "main": "index.js",
            "n8n": {
                "n8nNodesApiVersion": 1,
                "credentials": ["dist/credentials/VideoStudioApi.credentials.js"],
                "nodes": [
                    "dist/nodes/VideoStudio/VideoStudio.node.js",
                    "dist/nodes/VideoStudio/VideoStudioTrigger.node.js",
                ],
            },
        },
        "videoStudioApi.credentials.json": {
            "name": "videoStudioApi",
            "displayName": "Video Studio API",
            "documentationUrl": f"{base}/llms.txt",
            "properties": [
                {
                    "displayName": "Base URL",
                    "name": "baseUrl",
                    "type": "string",
                    "default": base,
                    "required": True,
                },
                {
                    "displayName": "API Key",
                    "name": "apiKey",
                    "type": "string",
                    "typeOptions": {"password": True},
                    "default": "",
                    "required": True,
                },
                {
                    "displayName": "Webhook Signing Secret",
                    "name": "webhookSecret",
                    "type": "string",
                    "typeOptions": {"password": True},
                    "default": "",
                    "required": False,
                },
            ],
            "authenticate": {
                "type": "generic",
                "properties": {
                    "headers": {
                        "Authorization": "=Bearer {{$credentials.apiKey}}",
                    },
                },
            },
            "test": {
                "request": {
                    "baseURL": "={{$credentials.baseUrl}}",
                    "url": "/v1/jobs",
                    "method": "GET",
                    "qs": {"limit": 1},
                },
            },
        },
        "VideoStudio.node.json": {
            "name": "videoStudio",
            "displayName": "Video Studio",
            "version": 1,
            "description": "Create and inspect Video Studio render jobs",
            "group": ["transform"],
            "defaults": {"name": "Video Studio"},
            "inputs": ["main"],
            "outputs": ["main"],
            "credentials": [{"name": "videoStudioApi", "required": True}],
            "requestDefaults": {
                "baseURL": base,
                "headers": {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            },
            "operations": ["job:create", "job:get", "job:listFiles"],
            "properties": [
                {
                    "displayName": "Resource",
                    "name": "resource",
                    "type": "options",
                    "default": "job",
                    "options": [{"name": "Job", "value": "job"}],
                },
                {
                    "displayName": "Operation",
                    "name": "operation",
                    "type": "options",
                    "default": "create",
                    "displayOptions": {"show": {"resource": ["job"]}},
                    "options": [
                        {
                            "name": "Create",
                            "value": "create",
                            "action": "job:create",
                            "routing": {"request": {"method": "POST", "url": "/v1/jobs"}},
                        },
                        {
                            "name": "Get",
                            "value": "get",
                            "action": "job:get",
                            "routing": {"request": {"method": "GET", "url": "=/v1/jobs/{{$parameter.jobId}}"}},
                        },
                        {
                            "name": "List Files",
                            "value": "listFiles",
                            "action": "job:listFiles",
                            "routing": {
                                "request": {"method": "GET", "url": "=/v1/jobs/{{$parameter.jobId}}/files"},
                            },
                        },
                    ],
                },
                {
                    "displayName": "Topic",
                    "name": "topic",
                    "type": "string",
                    "required": True,
                    "default": "",
                    "displayOptions": {"show": {"resource": ["job"], "operation": ["create"]}},
                },
                {
                    "displayName": "Template",
                    "name": "template",
                    "type": "options",
                    "default": templates.DEFAULT_TEMPLATE,
                    "options": template_options,
                    "displayOptions": {"show": {"resource": ["job"], "operation": ["create"]}},
                },
                {
                    "displayName": "Voice",
                    "name": "voice",
                    "type": "options",
                    "default": resolved_voices[0].id,
                    "options": voice_options,
                    "displayOptions": {"show": {"resource": ["job"], "operation": ["create"]}},
                },
                {
                    "displayName": "Idempotency Key",
                    "name": "idempotencyKey",
                    "type": "string",
                    "default": "",
                    "displayOptions": {"show": {"resource": ["job"], "operation": ["create"]}},
                },
                {
                    "displayName": "Job ID",
                    "name": "jobId",
                    "type": "string",
                    "required": True,
                    "default": "",
                    "displayOptions": {"show": {"resource": ["job"], "operation": ["get", "listFiles"]}},
                },
            ],
        },
        "VideoStudioTrigger.node.json": {
            "name": "videoStudioTrigger",
            "displayName": "Video Studio Trigger",
            "version": 1,
            "description": "Triggers workflows via signed Video Studio job completion webhooks",
            "group": ["trigger"],
            "defaults": {"name": "Video Studio Trigger"},
            "inputs": [],
            "outputs": ["main"],
            "credentials": [{"name": "videoStudioApi", "required": True}],
            "webhooks": [
                {
                    "name": "default",
                    "httpMethod": "POST",
                    "responseMode": "onReceived",
                    "path": "video-studio",
                },
            ],
            "webhookMethods": {
                "default": {
                    "checkExists": {"method": "GET", "url": f"{base}/v1/webhooks/subscriptions"},
                    "create": {
                        "method": "POST",
                        "url": f"{base}/v1/webhooks/subscriptions",
                        "connector": "n8n",
                    },
                    "delete": {
                        "method": "DELETE",
                        "url": f"{base}/v1/webhooks/subscriptions/{{{{$webhookData.subscriptionId}}}}",
                    },
                },
            },
            "verification": {
                "signatureHeader": SIGNATURE_HEADER,
                "deliveryHeader": DELIVERY_HEADER,
                "eventHeader": EVENT_HEADER,
                "toleranceSeconds": DEFAULT_TOLERANCE_S,
            },
            "properties": [
                {
                    "displayName": "Events",
                    "name": "events",
                    "type": "multiOptions",
                    "required": True,
                    "default": ["job.succeeded"],
                    "options": event_options,
                },
            ],
        },
    }


def build_make_custom_app(
    base_url: str = DEFAULT_BASE_URL,
    *,
    voices_list: Sequence[voices.Voice | str] | None = None,
) -> dict[str, Any]:
    """Generate a schema-valid Make (Integromat) custom app manifest for Video Studio."""
    base = _validate_base_url(base_url)
    resolved_voices = canonical_voices(voices_list)
    sorted_tpls = _sorted_templates()

    return {
        "name": "video-studio",
        "label": "Video Studio",
        "version": "1.0.0",
        "base": {
            "baseUrl": base,
            "headers": {
                "Authorization": "Bearer {{connection.apiKey}}",
                "Accept": "application/json",
            },
            "response": {
                "error": {
                    "message": "[{{statusCode}}] {{body.detail}}",
                },
            },
        },
        "connection": {
            "label": "Video Studio API Key",
            "type": "apiKey",
            "url": f"{base}/v1/jobs?limit=1",
            "method": "GET",
            "headers": {
                "Authorization": "Bearer {{parameters.apiKey}}",
            },
            "parameters": [
                {"name": "apiKey", "label": "API Key", "type": "password", "required": True},
                {"name": "webhookSecret", "label": "Webhook Signing Secret", "type": "password", "required": False},
            ],
        },
        "rpcs": {
            "listTemplates": {
                "label": "List Video Templates",
                "url": "/v1/templates",
                "method": "GET",
                "response": {
                    "iterate": "{{body}}",
                    "output": {"label": "{{item.name}}", "value": "{{item.id}}"},
                },
                "staticFallback": [{"label": tpl.name, "value": tpl.id} for tpl in sorted_tpls],
            },
            "listVoices": {
                "label": "List Narration Voices",
                "url": "/v1/voices",
                "method": "GET",
                "response": {
                    "iterate": "{{body}}",
                    "output": {"label": "{{item.name}}", "value": "{{item.id}}"},
                },
                "staticFallback": [
                    {"label": v.name, "value": v.id, "language": v.language, "gender": v.gender}
                    for v in resolved_voices
                ],
            },
        },
        "modules": {
            "createJob": {
                "label": "Create Video Job",
                "type": "action",
                "url": "/v1/jobs",
                "method": "POST",
                "headers": {
                    IDEMPOTENCY_HEADER: "{{parameters.idempotencyKey}}",
                    "Content-Type": "application/json",
                },
                "body": {
                    "topic": "{{parameters.topic}}",
                    "template": "{{parameters.template}}",
                    "voice": "{{parameters.voice}}",
                },
                "parameters": [
                    {"name": "topic", "label": "Topic", "type": "text", "required": True},
                    {
                        "name": "template",
                        "label": "Template",
                        "type": "select",
                        "options": "rpc://listTemplates",
                        "default": templates.DEFAULT_TEMPLATE,
                    },
                    {
                        "name": "voice",
                        "label": "Voice",
                        "type": "select",
                        "options": "rpc://listVoices",
                        "required": False,
                    },
                    {"name": "idempotencyKey", "label": "Idempotency Key", "type": "text", "required": False},
                ],
                "interface": [
                    {"name": "id", "type": "text", "label": "Job ID"},
                    {"name": "status", "type": "text", "label": "Status"},
                    {"name": "topic", "type": "text", "label": "Topic"},
                    {"name": "template", "type": "text", "label": "Template"},
                ],
            },
            "getJob": {
                "label": "Get Video Job",
                "type": "search",
                "url": "/v1/jobs/{{parameters.jobId}}",
                "method": "GET",
                "parameters": [
                    {"name": "jobId", "label": "Job ID", "type": "text", "required": True},
                ],
                "interface": [
                    {"name": "id", "type": "text", "label": "Job ID"},
                    {"name": "status", "type": "text", "label": "Status"},
                    {"name": "duration_ms", "type": "number", "label": "Duration (ms)"},
                ],
            },
        },
        "webhooks": {
            "jobFinished": {
                "label": "Watch Finished Jobs",
                "type": "web-shared",
                "dedicated": True,
                "events": list(SUPPORTED_EVENTS),
                "verification": {
                    "signatureHeader": SIGNATURE_HEADER,
                    "deliveryHeader": DELIVERY_HEADER,
                    "toleranceSeconds": DEFAULT_TOLERANCE_S,
                },
                "attach": {
                    "url": f"{base}/v1/webhooks/subscriptions",
                    "method": "POST",
                    "body": {
                        "connector": "make",
                        "target_url": "{{webhook.url}}",
                        "events": "{{parameters.events}}",
                    },
                    "response": {
                        "data": {"externalHookId": "{{body.id}}"},
                    },
                },
                "detach": {
                    "url": f"{base}/v1/webhooks/subscriptions/{{{{webhook.externalHookId}}}}",
                    "method": "DELETE",
                },
                "output": {
                    "delivery_id": "{{headers.`x-vs-delivery`}}",
                    "event": "{{body.event}}",
                    "job": "{{body.job}}",
                },
            },
        },
    }


def build_zapier_app_definition(
    base_url: str = DEFAULT_BASE_URL,
    *,
    voices_list: Sequence[voices.Voice | str] | None = None,
) -> dict[str, Any]:
    """Generate a submission-ready Zapier Platform app definition with REST Hooks and polling fallback."""
    base = _validate_base_url(base_url)
    resolved_voices = canonical_voices(voices_list)
    sorted_tpls = _sorted_templates()

    template_choices = {tpl.id: tpl.name for tpl in sorted_tpls}
    voice_choices = {v.id: f"{v.name} ({v.language_name}, {v.gender})" for v in resolved_voices}
    event_choices = {ev: _EVENT_LABELS[ev] for ev in SUPPORTED_EVENTS}

    sample_job = {
        "id": "00000000-0000-4000-8000-000000000001",
        "status": "succeeded",
        "topic": "How ocean tides work",
        "template": templates.DEFAULT_TEMPLATE,
        "duration_ms": 12000,
        "created_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:25+00:00",
        "url": f"{base}/v1/jobs/00000000-0000-4000-8000-000000000001",
        "files_url": f"{base}/v1/jobs/00000000-0000-4000-8000-000000000001/files",
    }

    job_output_fields = [
        {"key": "id", "label": "Job ID", "type": "string"},
        {"key": "status", "label": "Job Status", "type": "string"},
        {"key": "topic", "label": "Topic", "type": "string"},
        {"key": "template", "label": "Template", "type": "string"},
        {"key": "duration_ms", "label": "Duration (ms)", "type": "integer"},
        {"key": "url", "label": "Job URL", "type": "string"},
        {"key": "files_url", "label": "Files URL", "type": "string"},
    ]

    return {
        "version": "1.0.0",
        "platformVersion": "15.0.0",
        "authentication": {
            "type": "custom",
            "fields": [
                {"key": "api_key", "label": "API Key", "type": "password", "required": True},
                {
                    "key": "base_url",
                    "label": "Video Studio Server URL",
                    "type": "string",
                    "required": True,
                    "default": base,
                },
                {
                    "key": "webhook_secret",
                    "label": "Webhook Signing Secret",
                    "type": "password",
                    "required": False,
                },
            ],
            "test": {
                "url": f"{base}/v1/jobs",
                "method": "GET",
                "params": {"limit": 1},
                "headers": {"Authorization": "Bearer {{bundle.authData.api_key}}"},
            },
            "connectionLabel": "Video Studio ({{bundle.authData.base_url}})",
        },
        "beforeRequest": [
            {
                "name": "addBearerToken",
                "header": "Authorization",
                "value": "Bearer {{bundle.authData.api_key}}",
            },
        ],
        "creates": {
            "create_job": {
                "key": "create_job",
                "noun": "Job",
                "display": {
                    "label": "Create Video Job",
                    "description": "Submits a new short-form video render job to Video Studio.",
                },
                "operation": {
                    "inputFields": [
                        {"key": "topic", "label": "Topic", "type": "string", "required": True},
                        {
                            "key": "template",
                            "label": "Template",
                            "type": "string",
                            "required": False,
                            "default": templates.DEFAULT_TEMPLATE,
                            "choices": template_choices,
                        },
                        {
                            "key": "voice",
                            "label": "Voice",
                            "type": "string",
                            "required": False,
                            "choices": voice_choices,
                        },
                        {
                            "key": "idempotency_key",
                            "label": "Idempotency Key",
                            "type": "string",
                            "required": False,
                        },
                    ],
                    "perform": {
                        "url": f"{base}/v1/jobs",
                        "method": "POST",
                        "headers": {
                            "Authorization": "Bearer {{bundle.authData.api_key}}",
                            IDEMPOTENCY_HEADER: "{{bundle.inputData.idempotency_key}}",
                        },
                        "body": {
                            "topic": "{{bundle.inputData.topic}}",
                            "template": "{{bundle.inputData.template}}",
                            "voice": "{{bundle.inputData.voice}}",
                        },
                    },
                    "sample": sample_job,
                    "outputFields": job_output_fields,
                },
            },
        },
        "triggers": {
            "job_finished": {
                "key": "job_finished",
                "noun": "Finished Job",
                "display": {
                    "label": "Job Finished",
                    "description": "Triggers via signed REST Hook when a Video Studio job reaches a terminal state.",
                },
                "operation": {
                    "type": "hook",
                    "inputFields": [
                        {
                            "key": "events",
                            "label": "Events",
                            "type": "string",
                            "list": True,
                            "required": False,
                            "default": "job.succeeded",
                            "choices": event_choices,
                        },
                    ],
                    "performSubscribe": {
                        "url": f"{base}/v1/webhooks/subscriptions",
                        "method": "POST",
                        "body": {
                            "connector": "zapier",
                            "target_url": "{{bundle.targetUrl}}",
                            "events": "{{bundle.inputData.events}}",
                        },
                    },
                    "performUnsubscribe": {
                        "url": f"{base}/v1/webhooks/subscriptions/{{{{bundle.subscribeData.id}}}}",
                        "method": "DELETE",
                    },
                    "perform": {
                        "type": "inbound_rest_hook",
                        "signatureHeader": SIGNATURE_HEADER,
                        "deliveryHeader": DELIVERY_HEADER,
                        "eventHeader": EVENT_HEADER,
                        "toleranceSeconds": DEFAULT_TOLERANCE_S,
                    },
                    "performList": {
                        "url": f"{base}/v1/jobs",
                        "method": "GET",
                        "params": {"status": "succeeded", "limit": 10},
                    },
                    "sample": {
                        "id": "00000000-0000-4000-8000-000000000099",
                        "delivery_id": "00000000-0000-4000-8000-000000000099",
                        "event": "job.succeeded",
                        "job": sample_job,
                    },
                    "outputFields": [
                        {"key": "id", "label": "Delivery ID", "type": "string"},
                        {"key": "event", "label": "Event", "type": "string"},
                        *[
                            {"key": f"job__{f['key']}", "label": f["label"], "type": f["type"]}
                            for f in job_output_fields
                        ],
                    ],
                },
            },
        },
    }


def _require_mapping(obj: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise AutomationConnectorError(f"{path} must be an object")
    return obj


def _require_https_in_descriptor(url: Any, path: str) -> None:
    if not isinstance(url, str) or webhooks.url_shape_problem(url) is not None:
        raise AutomationConnectorError(f"{path} must be a valid https URL")


def _require_unsubscribe_template_url(url: Any, *, placeholder: str, path: str) -> None:
    if not isinstance(url, str) or not url.endswith(f"/v1/webhooks/subscriptions/{placeholder}"):
        raise AutomationConnectorError(f"{path} must end with /v1/webhooks/subscriptions/{placeholder}")
    concrete_url = url.replace(placeholder, "sub_placeholder_check")
    if "{" in concrete_url or "}" in concrete_url or webhooks.url_shape_problem(concrete_url) is not None:
        raise AutomationConnectorError(f"{path} must be a valid https URL with escaped {placeholder}")


def validate_connector_descriptors(
    *,
    n8n_pkg: Mapping[str, Any],
    make_app: Mapping[str, Any],
    zapier_app: Mapping[str, Any],
    voices_list: Sequence[voices.Voice | str] | None = None,
) -> dict[str, Any]:
    """Structurally validate n8n, Make, and Zapier connector descriptors and option parity."""
    expected_templates = set(templates.TEMPLATES.keys())
    expected_voices = {v.id for v in canonical_voices(voices_list)}
    expected_events = set(SUPPORTED_EVENTS)

    # 1. Validate n8n community node package
    n8n_map = _require_mapping(n8n_pkg, "n8n_pkg")
    for artifact in (
        "package.json",
        "videoStudioApi.credentials.json",
        "VideoStudio.node.json",
        "VideoStudioTrigger.node.json",
    ):
        if artifact not in n8n_map:
            raise AutomationConnectorError(f"n8n_pkg missing required artifact {artifact}")

    pkg_json = _require_mapping(n8n_map["package.json"], "n8n_pkg['package.json']")
    n8n_meta = _require_mapping(pkg_json.get("n8n"), "package.json.n8n")
    if n8n_meta.get("n8nNodesApiVersion") != 1 or not n8n_meta.get("credentials") or not n8n_meta.get("nodes"):
        raise AutomationConnectorError("n8n package.json missing n8nNodesApiVersion=1, credentials, or nodes")

    creds_json = _require_mapping(n8n_map["videoStudioApi.credentials.json"], "videoStudioApi.credentials.json")
    auth_headers = (
        _require_mapping(creds_json.get("authenticate"), "credentials.authenticate")
        .get("properties", {})
        .get("headers", {})
    )
    if "Bearer" not in str(auth_headers.get("Authorization", "")):
        raise AutomationConnectorError("n8n credentials must send Authorization: Bearer header")
    cred_props = {p.get("name"): p for p in creds_json.get("properties", []) if isinstance(p, Mapping)}
    _require_https_in_descriptor(cred_props.get("baseUrl", {}).get("default"), "n8n credentials.baseUrl")
    if creds_json.get("test", {}).get("request", {}).get("url") != "/v1/jobs":
        raise AutomationConnectorError("n8n credentials must test GET /v1/jobs")

    action_node = _require_mapping(n8n_map["VideoStudio.node.json"], "VideoStudio.node.json")
    if set(action_node.get("operations", [])) != {"job:create", "job:get", "job:listFiles"}:
        raise AutomationConnectorError("n8n VideoStudio node must declare job:create, job:get, and job:listFiles")
    _require_https_in_descriptor(
        action_node.get("requestDefaults", {}).get("baseURL"),
        "n8n VideoStudio.requestDefaults.baseURL",
    )
    n8n_props = {p.get("name"): p for p in action_node.get("properties", []) if isinstance(p, Mapping)}
    n8n_tpl_ids = {opt.get("value") for opt in n8n_props.get("template", {}).get("options", [])}
    n8n_voice_ids = {opt.get("value") for opt in n8n_props.get("voice", {}).get("options", [])}
    if n8n_tpl_ids != expected_templates:
        raise AutomationConnectorError("n8n template options out of parity with TEMPLATES")
    if n8n_voice_ids != expected_voices:
        raise AutomationConnectorError("n8n voice options out of parity with canonical voices")

    trigger_node = _require_mapping(n8n_map["VideoStudioTrigger.node.json"], "VideoStudioTrigger.node.json")
    hook_methods = _require_mapping(trigger_node.get("webhookMethods"), "n8n trigger.webhookMethods").get("default", {})
    if "create" not in hook_methods or "delete" not in hook_methods:
        raise AutomationConnectorError("n8n trigger missing REST Hook create/delete methods")
    _require_https_in_descriptor(
        _require_mapping(hook_methods["create"], "n8n trigger.create").get("url"),
        "n8n trigger.create.url",
    )
    _require_unsubscribe_template_url(
        _require_mapping(hook_methods["delete"], "n8n trigger.delete").get("url"),
        placeholder="{{$webhookData.subscriptionId}}",
        path="n8n trigger.delete.url",
    )
    trig_props = {p.get("name"): p for p in trigger_node.get("properties", []) if isinstance(p, Mapping)}
    n8n_events = {opt.get("value") for opt in trig_props.get("events", {}).get("options", [])}
    if n8n_events != expected_events:
        raise AutomationConnectorError("n8n trigger events out of parity with SUPPORTED_EVENTS")

    # 2. Validate Make custom app descriptor
    make_map = _require_mapping(make_app, "make_app")
    for req_key in ("name", "version", "base", "connection", "rpcs", "modules", "webhooks"):
        if req_key not in make_map:
            raise AutomationConnectorError(f"make_app missing required section {req_key}")
    make_base = _require_mapping(make_map["base"], "make_app.base")
    _require_https_in_descriptor(make_base.get("baseUrl"), "make_app.base.baseUrl")
    if make_base.get("headers", {}).get("Authorization") != "Bearer {{connection.apiKey}}":
        raise AutomationConnectorError("make_app.base must authenticate via Bearer {{connection.apiKey}}")

    rpcs = _require_mapping(make_map["rpcs"], "make_app.rpcs")
    if "listTemplates" not in rpcs or "listVoices" not in rpcs:
        raise AutomationConnectorError("make_app.rpcs must define listTemplates and listVoices")
    make_tpl_ids = {item.get("value") for item in rpcs["listTemplates"].get("staticFallback", [])}
    make_voice_ids = {item.get("value") for item in rpcs["listVoices"].get("staticFallback", [])}
    if make_tpl_ids != expected_templates or make_voice_ids != expected_voices:
        raise AutomationConnectorError("make_app staticFallback options out of parity with templates or voices")

    modules = _require_mapping(make_map["modules"], "make_app.modules")
    if "createJob" not in modules or "getJob" not in modules:
        raise AutomationConnectorError("make_app.modules must define createJob and getJob")

    make_hook = _require_mapping(make_map["webhooks"], "make_app.webhooks").get("jobFinished")
    make_hook_map = _require_mapping(make_hook, "make_app.webhooks.jobFinished")
    if "attach" not in make_hook_map or "detach" not in make_hook_map:
        raise AutomationConnectorError("make_app.webhooks.jobFinished must define attach and detach REST Hook bindings")
    _require_https_in_descriptor(
        _require_mapping(make_hook_map["attach"], "make_app.webhooks.jobFinished.attach").get("url"),
        "make_app.webhooks.jobFinished.attach.url",
    )
    _require_unsubscribe_template_url(
        _require_mapping(make_hook_map["detach"], "make_app.webhooks.jobFinished.detach").get("url"),
        placeholder="{{webhook.externalHookId}}",
        path="make_app.webhooks.jobFinished.detach.url",
    )
    if set(make_hook_map.get("events", [])) != expected_events:
        raise AutomationConnectorError("make_app.webhooks.jobFinished events out of parity")

    # 3. Validate Zapier Platform app definition
    zap_map = _require_mapping(zapier_app, "zapier_app")
    for req_key in ("version", "platformVersion", "authentication", "creates", "triggers"):
        if req_key not in zap_map:
            raise AutomationConnectorError(f"zapier_app missing required section {req_key}")

    zap_auth = _require_mapping(zap_map["authentication"], "zapier_app.authentication")
    zap_test = _require_mapping(zap_auth.get("test"), "zapier_app.authentication.test")
    _require_https_in_descriptor(zap_test.get("url"), "zapier_app.authentication.test.url")
    if not zap_auth.get("connectionLabel"):
        raise AutomationConnectorError("zapier_app.authentication missing connectionLabel")

    create_job = _require_mapping(
        _require_mapping(zap_map["creates"], "zapier_app.creates").get("create_job"),
        "zapier_app.creates.create_job",
    )
    create_op = _require_mapping(create_job.get("operation"), "zapier_app.creates.create_job.operation")
    zap_inputs = {f.get("key"): f for f in create_op.get("inputFields", []) if isinstance(f, Mapping)}
    if not {"topic", "template", "voice", "idempotency_key"} <= set(zap_inputs.keys()):
        raise AutomationConnectorError("zapier_app.creates.create_job missing required inputFields")
    if set(zap_inputs["template"].get("choices", {}).keys()) != expected_templates:
        raise AutomationConnectorError("zapier_app template choices out of parity with TEMPLATES")
    if set(zap_inputs["voice"].get("choices", {}).keys()) != expected_voices:
        raise AutomationConnectorError("zapier_app voice choices out of parity with canonical voices")
    if not create_op.get("perform") or not create_op.get("sample") or not create_op.get("outputFields"):
        raise AutomationConnectorError("zapier_app.creates.create_job missing perform, sample, or outputFields")

    job_finished = _require_mapping(
        _require_mapping(zap_map["triggers"], "zapier_app.triggers").get("job_finished"),
        "zapier_app.triggers.job_finished",
    )
    trig_op = _require_mapping(job_finished.get("operation"), "zapier_app.triggers.job_finished.operation")
    if trig_op.get("type") != "hook":
        raise AutomationConnectorError("zapier_app.triggers.job_finished must use REST Hook type='hook'")
    for hook_field in ("performSubscribe", "performUnsubscribe", "perform", "performList", "sample", "outputFields"):
        if not trig_op.get(hook_field):
            raise AutomationConnectorError(f"zapier_app.triggers.job_finished missing required {hook_field}")
    _require_https_in_descriptor(
        _require_mapping(trig_op["performSubscribe"], "zapier_app.performSubscribe").get("url"),
        "zapier_app.performSubscribe.url",
    )
    _require_unsubscribe_template_url(
        _require_mapping(trig_op["performUnsubscribe"], "zapier_app.performUnsubscribe").get("url"),
        placeholder="{{bundle.subscribeData.id}}",
        path="zapier_app.performUnsubscribe.url",
    )
    perform_list = _require_mapping(trig_op["performList"], "zapier_app.triggers.job_finished.operation.performList")
    _require_https_in_descriptor(perform_list.get("url"), "zapier_app.performList.url")
    if perform_list.get("method") != "GET":
        raise AutomationConnectorError("zapier_app.performList must be a GET polling fallback")

    return {
        "valid": True,
        "connectors": ["n8n", "make", "zapier"],
        "template_ids": sorted(expected_templates),
        "voice_ids": sorted(expected_voices),
        "events": list(SUPPORTED_EVENTS),
    }


# ---------------------------------------------------------------------------
# SQLite WAL REST-Hook Subscription & Deduplication Store
# ---------------------------------------------------------------------------


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenant_secrets (
    tenant_id TEXT PRIMARY KEY,
    signing_secret TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_subscriptions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    connector TEXT NOT NULL,
    target_url TEXT NOT NULL,
    sanitized_url TEXT NOT NULL,
    events_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_webhook_subscriptions_tenant
    ON webhook_subscriptions (tenant_id, active);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id TEXT PRIMARY KEY,
    subscription_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    connector TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    status_code INTEGER,
    error TEXT,
    sanitized_target_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (subscription_id) REFERENCES webhook_subscriptions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_tenant
    ON webhook_deliveries (tenant_id, subscription_id);

CREATE TABLE IF NOT EXISTS processed_deliveries (
    tenant_id TEXT NOT NULL,
    connector TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, connector, delivery_id)
);

CREATE TABLE IF NOT EXISTS job_subscription_dispatches (
    subscription_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    dispatched_at TEXT NOT NULL,
    PRIMARY KEY (subscription_id, job_id),
    FOREIGN KEY (subscription_id) REFERENCES webhook_subscriptions(id) ON DELETE CASCADE
);
"""


def default_store_path(data_dir: Path | str) -> Path:
    """Return the canonical SQLite WAL path under VS_DATA_DIR for REST-hook subscriptions."""
    return Path(data_dir) / "catalog" / "automation_connectors.sqlite3"


class AutomationSubscriptionStore:
    """Tenant-isolated SQLite WAL store for connector secrets, REST-hook subscriptions, and dedupe."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA foreign_keys=ON")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def rotate_signing_secret(self, tenant_id: str) -> str:
        """Generate and persist a fresh whsec_ signing secret for tenant_id."""
        tid = validate_tenant_id(tenant_id)
        generated = webhooks.SECRET_PREFIX + secrets.token_urlsafe(32)
        now = _utcnow_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tenant_secrets (tenant_id, signing_secret, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    signing_secret = excluded.signing_secret,
                    updated_at = excluded.updated_at
                """,
                (tid, generated, now),
            )
        return generated

    def get_signing_secret(self, tenant_id: str) -> str:
        """Return the active signing secret for tenant_id, or raise 404 if unconfigured."""
        tid = validate_tenant_id(tenant_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT signing_secret FROM tenant_secrets WHERE tenant_id = ?",
                (tid,),
            ).fetchone()
        if row is None:
            raise AutomationConnectorNotFoundError("signing secret not found")
        return str(row["signing_secret"])

    def subscribe(
        self,
        tenant_id: str,
        *,
        connector: str,
        target_url: str,
        events: Sequence[str] = ("job.succeeded",),
    ) -> dict[str, Any]:
        """Register a validated public HTTPS REST Hook subscription for tenant_id."""
        tid = validate_tenant_id(tenant_id)
        conn_kind = _validate_connector(connector)
        normalized_events = _normalize_events(events)
        checked_url, _ips = _validate_public_target_url(target_url, label="target_url")
        sanitized = sanitize_target_url(checked_url)
        sub_id = f"sub_{uuid.uuid4().hex}"
        now = _utcnow_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO webhook_subscriptions
                    (id, tenant_id, connector, target_url, sanitized_url, events_json, active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (sub_id, tid, conn_kind, checked_url, sanitized, json.dumps(normalized_events), now),
            )

        return {
            "id": sub_id,
            "tenant_id": tid,
            "connector": conn_kind,
            "target_url": sanitized,
            "events": normalized_events,
            "active": True,
            "created_at": now,
        }

    def get_subscription(self, tenant_id: str, subscription_id: str) -> dict[str, Any]:
        """Fetch an active subscription strictly scoped to tenant_id, raising 404 otherwise."""
        tid = validate_tenant_id(tenant_id)
        sub_id = _validate_resource_id(subscription_id, "subscription_id")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, tenant_id, connector, sanitized_url, events_json, active, created_at
                FROM webhook_subscriptions
                WHERE id = ? AND tenant_id = ? AND active = 1
                """,
                (sub_id, tid),
            ).fetchone()
        if row is None:
            raise AutomationConnectorNotFoundError("subscription not found")
        return {
            "id": str(row["id"]),
            "tenant_id": str(row["tenant_id"]),
            "connector": str(row["connector"]),
            "target_url": str(row["sanitized_url"]),
            "events": json.loads(row["events_json"]),
            "active": bool(row["active"]),
            "created_at": str(row["created_at"]),
        }

    def list_subscriptions(self, tenant_id: str, *, connector: str | None = None) -> list[dict[str, Any]]:
        """List active REST Hook subscriptions for tenant_id."""
        tid = validate_tenant_id(tenant_id)
        conn_kind = _validate_connector(connector) if connector is not None else None
        with self._connect() as conn:
            if conn_kind is None:
                rows = conn.execute(
                    """
                    SELECT id, tenant_id, connector, sanitized_url, events_json, active, created_at
                    FROM webhook_subscriptions
                    WHERE tenant_id = ? AND active = 1
                    ORDER BY created_at ASC, id ASC
                    """,
                    (tid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, tenant_id, connector, sanitized_url, events_json, active, created_at
                    FROM webhook_subscriptions
                    WHERE tenant_id = ? AND connector = ? AND active = 1
                    ORDER BY created_at ASC, id ASC
                    """,
                    (tid, conn_kind),
                ).fetchall()

        return [
            {
                "id": str(r["id"]),
                "tenant_id": str(r["tenant_id"]),
                "connector": str(r["connector"]),
                "target_url": str(r["sanitized_url"]),
                "events": json.loads(r["events_json"]),
                "active": bool(r["active"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def unsubscribe(self, tenant_id: str, subscription_id: str) -> dict[str, Any]:
        """Deactivate a REST Hook subscription owned by tenant_id, raising 404 on unknown/other-tenant IDs."""
        tid = validate_tenant_id(tenant_id)
        sub_id = _validate_resource_id(subscription_id, "subscription_id")
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE webhook_subscriptions
                SET active = 0
                WHERE id = ? AND tenant_id = ? AND active = 1
                """,
                (sub_id, tid),
            )
            if cur.rowcount == 0:
                raise AutomationConnectorNotFoundError("subscription not found")
        return {"id": sub_id, "unsubscribed": True}

    def list_deliveries(
        self,
        tenant_id: str,
        *,
        subscription_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return sanitized webhook delivery records for tenant_id (404 on cross-tenant subscription_id)."""
        tid = validate_tenant_id(tenant_id)
        with self._connect() as conn:
            if subscription_id is not None:
                sub_id = _validate_resource_id(subscription_id, "subscription_id")
                owned = conn.execute(
                    "SELECT 1 FROM webhook_subscriptions WHERE id = ? AND tenant_id = ?",
                    (sub_id, tid),
                ).fetchone()
                if owned is None:
                    raise AutomationConnectorNotFoundError("subscription not found")
                rows = conn.execute(
                    """
                    SELECT id, subscription_id, connector, delivery_id, event, status,
                           status_code, error, sanitized_target_url, created_at
                    FROM webhook_deliveries
                    WHERE tenant_id = ? AND subscription_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (tid, sub_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, subscription_id, connector, delivery_id, event, status,
                           status_code, error, sanitized_target_url, created_at
                    FROM webhook_deliveries
                    WHERE tenant_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (tid,),
                ).fetchall()

        return [
            {
                "id": str(r["id"]),
                "subscription_id": str(r["subscription_id"]),
                "connector": str(r["connector"]),
                "delivery_id": str(r["delivery_id"]),
                "event": str(r["event"]),
                "status": str(r["status"]),
                "status_code": r["status_code"],
                "error": r["error"],
                "target_url": str(r["sanitized_target_url"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def claim_inbound_delivery(
        self,
        tenant_id: str,
        *,
        connector: str,
        delivery_id: str,
        event: str,
    ) -> bool:
        """Atomically record an X-VS-Delivery ID per (tenant_id, connector); False if already seen."""
        tid = validate_tenant_id(tenant_id)
        conn_kind = _validate_connector(connector)
        deliv = _validate_resource_id(delivery_id, "delivery_id")
        canonical_event = _normalize_event(event)
        now = _utcnow_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO processed_deliveries
                    (tenant_id, connector, delivery_id, event, received_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tid, conn_kind, deliv, canonical_event, now),
            )
            return cur.rowcount == 1

    def get_processed_delivery(
        self,
        tenant_id: str,
        *,
        connector: str,
        delivery_id: str,
    ) -> dict[str, Any]:
        """Inspect a processed delivery record for tenant_id, raising 404 if missing or cross-tenant."""
        tid = validate_tenant_id(tenant_id)
        conn_kind = _validate_connector(connector)
        deliv = _validate_resource_id(delivery_id, "delivery_id")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT tenant_id, connector, delivery_id, event, received_at
                FROM processed_deliveries
                WHERE tenant_id = ? AND connector = ? AND delivery_id = ?
                """,
                (tid, conn_kind, deliv),
            ).fetchone()
        if row is None:
            raise AutomationConnectorNotFoundError("processed delivery not found")
        return {
            "tenant_id": str(row["tenant_id"]),
            "connector": str(row["connector"]),
            "delivery_id": str(row["delivery_id"]),
            "event": str(row["event"]),
            "received_at": str(row["received_at"]),
        }

    def list_active_tenants_with_subscriptions(self) -> list[str]:
        """Return distinct tenant_ids that currently have at least one active REST-hook subscription."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT tenant_id FROM webhook_subscriptions WHERE active = 1 ORDER BY tenant_id ASC"
            ).fetchall()
        return [str(r["tenant_id"]) for r in rows]

    def has_job_dispatch(self, subscription_id: str, job_id: str) -> bool:
        """Return True if job_id has already been dispatched to subscription_id."""
        sub_id = _validate_resource_id(subscription_id, "subscription_id")
        jid = _validate_resource_id(job_id, "job_id")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM job_subscription_dispatches WHERE subscription_id = ? AND job_id = ?",
                (sub_id, jid),
            ).fetchone()
        return row is not None

    def dispatch_job_event(
        self,
        tenant_id: str,
        *,
        event: str,
        job_payload: Mapping[str, Any],
        delivery_id: str | None = None,
        now_ts: int | float | None = None,
        transport: httpx.BaseTransport | None = None,
        signing_secret: str | None = None,
        subscription_id: str | None = None,
        job_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Sign and POST a job lifecycle event to matching active subscription(s) for tenant_id."""
        tid = validate_tenant_id(tenant_id)
        canonical_event = _normalize_event(event)
        signing_key = signing_secret if signing_secret is not None else self.get_signing_secret(tid)
        if not signing_key:
            raise AutomationConnectorNotFoundError("signing secret not found")
        ts = int(time.time()) if now_ts is None else int(now_ts)

        with self._connect() as conn:
            if subscription_id is not None:
                sub_filter = _validate_resource_id(subscription_id, "subscription_id")
                rows = conn.execute(
                    """
                    SELECT id, connector, target_url, sanitized_url, events_json
                    FROM webhook_subscriptions
                    WHERE id = ? AND tenant_id = ? AND active = 1
                    """,
                    (sub_filter, tid),
                ).fetchall()
                if not rows:
                    raise AutomationConnectorNotFoundError("subscription not found")
            else:
                rows = conn.execute(
                    """
                    SELECT id, connector, target_url, sanitized_url, events_json
                    FROM webhook_subscriptions
                    WHERE tenant_id = ? AND active = 1
                    ORDER BY created_at ASC, id ASC
                    """,
                    (tid,),
                ).fetchall()

        validated_job_id = _validate_resource_id(job_id, "job_id") if job_id is not None else None
        outcomes: list[dict[str, Any]] = []
        for row in rows:
            subscribed_events = json.loads(row["events_json"])
            if subscription_id is None and canonical_event not in subscribed_events:
                continue

            sub_id = str(row["id"])
            conn_kind = str(row["connector"])
            raw_target_url = str(row["target_url"])
            sanitized_url = str(row["sanitized_url"])
            eff_delivery_id = (
                _validate_resource_id(delivery_id, "delivery_id") if delivery_id is not None else str(uuid.uuid4())
            )

            if validated_job_id is not None:
                with self._connect() as conn:
                    claimed = conn.execute(
                        """
                        INSERT OR IGNORE INTO job_subscription_dispatches
                            (subscription_id, job_id, delivery_id, dispatched_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (sub_id, validated_job_id, eff_delivery_id, _utcnow_iso()),
                    )
                    if claimed.rowcount == 0:
                        continue

            envelope = {
                "id": eff_delivery_id,
                "event": canonical_event,
                "job": dict(job_payload),
            }
            body_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
            sig = webhooks.sign(signing_key, ts, body_bytes)
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "VideoStudio-Webhook/1",
                DELIVERY_HEADER: eff_delivery_id,
                EVENT_HEADER: canonical_event,
                SIGNATURE_HEADER: sig,
            }

            code, err_word = _post_webhook_direct_ip(raw_target_url, body_bytes, headers, transport=transport)
            status = "delivered" if err_word is None else "failed"
            sanitized_err = scrub_secrets(err_word) if err_word is not None else None
            record_id = f"dlv_{uuid.uuid4().hex}"
            created_at = _utcnow_iso()

            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO webhook_deliveries
                        (id, subscription_id, tenant_id, connector, delivery_id, event,
                         status, status_code, error, sanitized_target_url, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        sub_id,
                        tid,
                        conn_kind,
                        eff_delivery_id,
                        canonical_event,
                        status,
                        code,
                        sanitized_err,
                        sanitized_url,
                        created_at,
                    ),
                )

            outcomes.append(
                {
                    "id": record_id,
                    "subscription_id": sub_id,
                    "connector": conn_kind,
                    "delivery_id": eff_delivery_id,
                    "event": canonical_event,
                    "status": status,
                    "status_code": code,
                    "error": sanitized_err,
                    "target_url": sanitized_url,
                    "created_at": created_at,
                }
            )

        return outcomes


def _post_webhook_direct_ip(
    url: str,
    body: bytes,
    headers: Mapping[str, str],
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[int | None, str | None]:
    """POST directly to the netguard-verified public IP with Host + SNI (DNS-rebinding defense)."""
    problem = webhooks.url_shape_problem(url)
    if problem is not None:
        return None, "invalid target URL"

    parts = urlsplit(url)
    assert parts.hostname is not None
    port = parts.port or 443
    try:
        ip = netguard.public_addresses(parts.hostname, port)[0]
    except ProviderError as exc:
        return None, ("host cannot be resolved" if exc.retryable else "host is not public")

    netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))

    try:
        with httpx.Client(
            timeout=DEFAULT_TIMEOUT_S,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as http:
            with http.stream(
                "POST",
                target,
                content=body,
                headers={**headers, "Host": parts.netloc},
                extensions={"sni_hostname": parts.hostname},
            ) as resp:
                code = resp.status_code
    except httpx.TimeoutException:
        return None, "timed out"
    except httpx.HTTPError as exc:
        return None, f"connection failed: {scrub_secrets(str(exc))}"

    if 200 <= code < 300:
        return code, None
    if 300 <= code < 400:
        return code, "redirect not followed"
    return code, "non-2xx response"


# ---------------------------------------------------------------------------
# Shared Runtime Base & Platform Connector Runtimes (n8n, Make, Zapier)
# ---------------------------------------------------------------------------


class _BaseConnectorRuntime:
    connector_name: str = "zapier"

    def __init__(
        self,
        tenant_id: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str,
        signing_secret: str | None = None,
        store: AutomationSubscriptionStore | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        tolerance_s: int = DEFAULT_TOLERANCE_S,
    ) -> None:
        self.tenant_id = validate_tenant_id(tenant_id)
        self.base_url = _validate_base_url(base_url)
        if not isinstance(api_key, str) or not api_key.strip():
            raise AutomationConnectorError("api_key must be a non-empty string")
        self._api_key = api_key.strip()
        self._signing_secret = signing_secret
        self.store = store
        self._transport = transport
        self.timeout_s = timeout_s
        self.tolerance_s = tolerance_s
        self._memory_seen: set[str] = set()
        self._memory_lock = threading.Lock()

    def _require_store(self) -> AutomationSubscriptionStore:
        if self.store is None:
            raise AutomationConnectorError("AutomationSubscriptionStore is required for subscription management")
        return self.store

    def _resolve_signing_secret(self) -> str:
        if self._signing_secret:
            return self._signing_secret
        if self.store is not None:
            return self.store.get_signing_secret(self.tenant_id)
        raise WebhookSignatureError("missing webhook signing secret")

    def _claim_delivery(self, delivery_id: str, event: str) -> bool:
        if self.store is not None:
            return self.store.claim_inbound_delivery(
                self.tenant_id,
                connector=self.connector_name,
                delivery_id=delivery_id,
                event=event,
            )
        deliv = _validate_resource_id(delivery_id, "delivery_id")
        with self._memory_lock:
            if deliv in self._memory_seen:
                return False
            self._memory_seen.add(deliv)
            return True

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> Any:
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        full_url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        try:
            netguard.require_public_https(full_url)
            parts = urlsplit(full_url)
            assert parts.hostname is not None
            port = parts.port or 443
            ip = netguard.public_addresses(parts.hostname, port)[0]
        except ProviderError as exc:
            msg = "API host cannot be resolved" if exc.retryable else "API URL must resolve to public addresses"
            raise ConnectorTargetError(msg) from exc

        netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        pinned_url = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
        req_headers: dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "Host": parts.netloc,
        }
        if extra_headers:
            req_headers.update(extra_headers)
        content: bytes | None = None
        if json_body is not None:
            req_headers["Content-Type"] = "application/json"
            content = json.dumps(dict(json_body), separators=(",", ":")).encode("utf-8")

        try:
            with httpx.Client(
                timeout=self.timeout_s,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as http:
                resp = http.request(
                    method,
                    pinned_url,
                    content=content,
                    headers=req_headers,
                    extensions={"sni_hostname": parts.hostname},
                )
        except httpx.HTTPError as exc:
            raise AutomationConnectorError(
                f"connector API request failed: {scrub_secrets(str(exc))}",
                status_code=502,
            ) from exc

        if 300 <= resp.status_code < 400:
            raise ConnectorTargetError("connector API refused HTTP redirect")
        if resp.status_code == 404:
            raise AutomationConnectorNotFoundError("requested Video Studio resource not found")
        if resp.status_code < 200 or resp.status_code >= 300:
            detail = scrub_secrets(resp.text[:300])
            raise AutomationConnectorError(
                f"connector API returned HTTP {resp.status_code}: {detail}",
                status_code=502 if resp.status_code >= 500 else 422,
            )

        try:
            return resp.json()
        except ValueError as exc:
            raise AutomationConnectorError("connector API returned invalid JSON", status_code=502) from exc

    def _post_create_job(
        self,
        *,
        topic: str,
        template: str = templates.DEFAULT_TEMPLATE,
        voice: str | None = None,
        idempotency_key: str | None = None,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(topic, str) or not topic.strip():
            raise AutomationConnectorError("topic must be a non-empty string")
        if template not in templates.TEMPLATES:
            raise AutomationConnectorError(f"unknown template id {template!r}")
        if voice is not None and voices.parse_voice_id(voice) is None:
            raise AutomationConnectorError(f"invalid Kokoro voice id {voice!r}")

        idem = (idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None) or (
            f"idem-{uuid.uuid4().hex}"
        )
        payload: dict[str, Any] = {"topic": topic.strip(), "template": template}
        if voice is not None:
            payload["voice"] = voice
        if extra_fields:
            for k, v in extra_fields.items():
                if k not in payload and v is not None:
                    payload[k] = v

        res = self._request_json(
            "POST",
            "/v1/jobs",
            json_body=payload,
            extra_headers={IDEMPOTENCY_HEADER: idem},
        )
        if not isinstance(res, dict):
            raise AutomationConnectorError("expected job object from POST /v1/jobs", status_code=502)
        return res

    def _verify_and_parse_webhook(
        self,
        body: bytes | str,
        headers: Mapping[str, str],
        *,
        allowed_events: Sequence[str] | None = None,
        now_ts: int | float | None = None,
    ) -> dict[str, Any] | None:
        sig_header = _header_ci(headers, SIGNATURE_HEADER)
        signing_key = self._resolve_signing_secret()
        verified_ts = verify_webhook_signature(
            signing_key,
            sig_header,
            body,
            now_ts=now_ts,
            tolerance_s=self.tolerance_s,
        )

        raw_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AutomationConnectorError("webhook body is not valid UTF-8 JSON") from exc
        if not isinstance(parsed, Mapping):
            raise AutomationConnectorError("webhook payload must be a JSON object")

        header_deliv = _header_ci(headers, DELIVERY_HEADER)
        body_deliv = parsed.get("id")
        if header_deliv and body_deliv and str(header_deliv) != str(body_deliv):
            raise WebhookSignatureError("X-VS-Delivery header does not match payload id")
        delivery_id = str(header_deliv or body_deliv or "")
        if not delivery_id:
            raise AutomationConnectorError("missing X-VS-Delivery identifier")

        header_event = _header_ci(headers, EVENT_HEADER)
        body_event = parsed.get("event")
        if header_event and body_event and _normalize_event(str(header_event)) != _normalize_event(str(body_event)):
            raise WebhookSignatureError("X-VS-Event header does not match payload event")
        raw_event = str(header_event or body_event or "")
        canonical_event = _normalize_event(raw_event)

        if allowed_events is not None:
            permitted = set(_normalize_events(allowed_events))
            if canonical_event not in permitted:
                return None

        if not self._claim_delivery(delivery_id, canonical_event):
            return None

        job_obj = parsed.get("job")
        return {
            "id": delivery_id,
            "delivery_id": delivery_id,
            "event": canonical_event,
            "job": dict(job_obj) if isinstance(job_obj, Mapping) else {},
            "verified_timestamp": verified_ts,
        }


class N8nConnectorRuntime(_BaseConnectorRuntime):
    """Runtime adapter for the Video Studio n8n action node and instant webhook trigger."""

    connector_name = "n8n"

    def create_job(
        self,
        *,
        topic: str,
        template: str = templates.DEFAULT_TEMPLATE,
        voice: str | None = None,
        idempotency_key: str | None = None,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._post_create_job(
            topic=topic,
            template=template,
            voice=voice,
            idempotency_key=idempotency_key,
            extra_fields=extra_fields,
        )

    def get_job(self, job_id: str) -> dict[str, Any]:
        jid = _validate_resource_id(job_id, "job_id")
        res = self._request_json("GET", f"/v1/jobs/{jid}")
        if not isinstance(res, dict):
            raise AutomationConnectorError("expected job object from GET /v1/jobs/{id}", status_code=502)
        return res

    def list_job_files(self, job_id: str) -> dict[str, Any]:
        jid = _validate_resource_id(job_id, "job_id")
        res = self._request_json("GET", f"/v1/jobs/{jid}/files")
        if not isinstance(res, dict):
            raise AutomationConnectorError("expected files manifest from GET /v1/jobs/{id}/files", status_code=502)
        return res

    def execute_operation(self, operation: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if operation == "job:create":
            return self.create_job(
                topic=str(params.get("topic", "")),
                template=str(params.get("template", templates.DEFAULT_TEMPLATE)),
                voice=params.get("voice"),
                idempotency_key=params.get("idempotency_key") or params.get("idempotencyKey"),
            )
        if operation == "job:get":
            return self.get_job(str(params.get("jobId") or params.get("job_id") or ""))
        if operation == "job:listFiles":
            return self.list_job_files(str(params.get("jobId") or params.get("job_id") or ""))
        raise AutomationConnectorError(f"unsupported n8n operation {operation!r}")

    def subscribe_webhook(
        self,
        *,
        target_url: str,
        events: Sequence[str] = ("job.succeeded",),
    ) -> dict[str, Any]:
        return self._require_store().subscribe(
            self.tenant_id,
            connector="n8n",
            target_url=target_url,
            events=events,
        )

    def unsubscribe_webhook(self, subscription_id: str) -> dict[str, Any]:
        return self._require_store().unsubscribe(self.tenant_id, subscription_id)

    def handle_webhook(
        self,
        body: bytes | str,
        headers: Mapping[str, str],
        *,
        allowed_events: Sequence[str] | None = None,
        now_ts: int | float | None = None,
    ) -> list[dict[str, Any]]:
        normalized = self._verify_and_parse_webhook(
            body,
            headers,
            allowed_events=allowed_events,
            now_ts=now_ts,
        )
        if normalized is None:
            return []
        return [{"json": normalized}]


class MakeConnectorRuntime(_BaseConnectorRuntime):
    """Runtime adapter for the Video Studio Make (Integromat) custom app RPCs, modules, and instant webhooks."""

    connector_name = "make"

    def rpc_list_templates(self) -> list[dict[str, Any]]:
        res = self._request_json("GET", "/v1/templates")
        items = res.get("templates", []) if isinstance(res, Mapping) else res
        if not isinstance(items, list):
            raise AutomationConnectorError("expected template list from GET /v1/templates", status_code=502)
        return [
            {"label": str(item.get("name", item.get("id", ""))), "value": str(item["id"])}
            for item in items
            if isinstance(item, Mapping) and "id" in item
        ]

    def rpc_list_voices(self) -> list[dict[str, Any]]:
        res = self._request_json("GET", "/v1/voices")
        items = res.get("voices", []) if isinstance(res, Mapping) else res
        if not isinstance(items, list):
            raise AutomationConnectorError("expected voice list from GET /v1/voices", status_code=502)
        return [
            {
                "label": str(item.get("name", item["id"])),
                "value": str(item["id"]),
                "language": item.get("language"),
                "gender": item.get("gender"),
            }
            for item in items
            if isinstance(item, Mapping) and "id" in item
        ]

    def execute_create_job(
        self,
        *,
        topic: str,
        template: str = templates.DEFAULT_TEMPLATE,
        voice: str | None = None,
        idempotency_key: str | None = None,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._post_create_job(
            topic=topic,
            template=template,
            voice=voice,
            idempotency_key=idempotency_key,
            extra_fields=extra_fields,
        )

    def execute_get_job(self, job_id: str) -> dict[str, Any]:
        jid = _validate_resource_id(job_id, "job_id")
        res = self._request_json("GET", f"/v1/jobs/{jid}")
        if not isinstance(res, dict):
            raise AutomationConnectorError("expected job object from GET /v1/jobs/{id}", status_code=502)
        return res

    def attach_webhook(
        self,
        *,
        target_url: str,
        events: Sequence[str] = ("job.succeeded",),
    ) -> dict[str, Any]:
        return self._require_store().subscribe(
            self.tenant_id,
            connector="make",
            target_url=target_url,
            events=events,
        )

    def detach_webhook(self, subscription_id: str) -> dict[str, Any]:
        return self._require_store().unsubscribe(self.tenant_id, subscription_id)

    def handle_instant_webhook(
        self,
        body: bytes | str,
        headers: Mapping[str, str],
        *,
        allowed_events: Sequence[str] | None = None,
        now_ts: int | float | None = None,
    ) -> dict[str, Any] | None:
        return self._verify_and_parse_webhook(
            body,
            headers,
            allowed_events=allowed_events,
            now_ts=now_ts,
        )


class ZapierConnectorRuntime(_BaseConnectorRuntime):
    """Runtime adapter for Zapier REST Hooks (subscribe/unsubscribe/perform/performList) and create_job."""

    connector_name = "zapier"

    def create_job(
        self,
        *,
        topic: str,
        template: str = templates.DEFAULT_TEMPLATE,
        voice: str | None = None,
        idempotency_key: str | None = None,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._post_create_job(
            topic=topic,
            template=template,
            voice=voice,
            idempotency_key=idempotency_key,
            extra_fields=extra_fields,
        )

    def perform_subscribe(
        self,
        *,
        target_url: str,
        events: Sequence[str] = ("job.succeeded",),
    ) -> dict[str, Any]:
        return self._require_store().subscribe(
            self.tenant_id,
            connector="zapier",
            target_url=target_url,
            events=events,
        )

    def perform_unsubscribe(self, subscription_id: str) -> dict[str, Any]:
        return self._require_store().unsubscribe(self.tenant_id, subscription_id)

    def perform_list(self, *, status: str = "succeeded", limit: int = 10) -> list[dict[str, Any]]:
        if limit < 1 or limit > 100:
            raise AutomationConnectorError("limit must be between 1 and 100")
        res = self._request_json("GET", "/v1/jobs", params={"status": status, "limit": limit})
        items = res.get("jobs", []) if isinstance(res, Mapping) else res
        if not isinstance(items, list):
            raise AutomationConnectorError("expected job list from GET /v1/jobs", status_code=502)
        return [dict(item) for item in items if isinstance(item, Mapping)]

    def perform_hook(
        self,
        body: bytes | str,
        headers: Mapping[str, str],
        *,
        allowed_events: Sequence[str] | None = None,
        now_ts: int | float | None = None,
    ) -> list[dict[str, Any]]:
        normalized = self._verify_and_parse_webhook(
            body,
            headers,
            allowed_events=allowed_events,
            now_ts=now_ts,
        )
        if normalized is None:
            return []
        return [normalized]


__all__ = [
    "AutomationConnectorError",
    "AutomationConnectorNotFoundError",
    "AutomationSubscriptionStore",
    "ConnectorTargetError",
    "DEFAULT_BASE_URL",
    "DEFAULT_TOLERANCE_S",
    "DELIVERY_HEADER",
    "EVENT_HEADER",
    "IDEMPOTENCY_HEADER",
    "MakeConnectorRuntime",
    "N8nConnectorRuntime",
    "SIGNATURE_HEADER",
    "SUPPORTED_CONNECTORS",
    "SUPPORTED_EVENTS",
    "WebhookSignatureError",
    "ZapierConnectorRuntime",
    "build_make_custom_app",
    "build_n8n_node_package",
    "build_zapier_app_definition",
    "canonical_voices",
    "sanitize_target_url",
    "scrub_secrets",
    "validate_connector_descriptors",
    "validate_tenant_id",
    "verify_webhook_signature",
]
