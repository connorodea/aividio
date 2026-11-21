"""Handoff Bot: logs APPROVED draft clips to Notion or a signed social-scheduler webhook.

Guardrail: refuses any clip whose status is not `'approved'` or `'handed_off'`, refuses any clip
that failed QA guardrails, and enforces `auto_publish=False`.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
from datetime import UTC, datetime

from .models import ClipDraftRecord, HandoffReceipt
from .netguard import (
    SSRFError,
    request_bytes,
    sanitize_error_message,
    validate_and_pin_url,
    webhook_loopback_allowed,
)


class HandoffError(RuntimeError):
    """Raised when a handoff guardrail, configuration check, or remote call fails."""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_draft_for_handoff(draft: ClipDraftRecord, publish_mode: str) -> None:
    if publish_mode not in ("draft", "scheduled"):
        raise HandoffError("publish_mode must be 'draft' or 'scheduled'", status_code=422)
    if draft.status not in ("approved", "handed_off"):
        raise HandoffError(f"clip {draft.id} is {draft.status!r}; approve the draft before handoff", status_code=409)
    if not bool((draft.qa or {}).get("passed")):
        raise HandoffError(f"clip {draft.id} failed QA guardrails; cannot hand off", status_code=409)


def handoff_to_notion(
    draft: ClipDraftRecord,
    database_id: str | None = None,
    notion_token: str | None = None,
    publish_mode: str = "draft",
) -> HandoffReceipt:
    """Create a Notion database page logging the approved clip asset, virality score, and verbatim quote."""
    _validate_draft_for_handoff(draft, publish_mode)
    token = (notion_token or os.environ.get("NOTION_API_KEY") or "").strip()
    db_id = (database_id or os.environ.get("NOTION_DATABASE_ID") or "").strip()
    if not token or not db_id:
        raise HandoffError("NOTION_API_KEY and NOTION_DATABASE_ID are required for Notion handoff", status_code=422)

    payload = {
        "parent": {"database_id": db_id},
        "properties": {
            "Name": {"title": [{"text": {"content": draft.title[:100]}}]},
        },
        "children": [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": (
                                    f"Source: {draft.source}\n"
                                    f"Window: {draft.start_ms / 1000:.1f}s - {draft.end_ms / 1000:.1f}s "
                                    f"({draft.duration_ms / 1000:.1f}s) | Layout: {draft.layout_used}\n"
                                    f"Virality: {draft.virality.get('total', 0)}/100 | Publish mode: {publish_mode}\n"
                                    f"MP4: {draft.mp4_path}\n\n"
                                    f"Verbatim Quote:\n\"{draft.quote_text[:1400]}\""
                                )
                            },
                        }
                    ]
                },
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    try:
        resp = request_bytes(
            "https://api.notion.com/v1/pages",
            method="POST",
            headers=headers,
            body=raw,
            allow_http=False,
            allow_loopback=False,
            timeout_s=25.0,
            max_bytes=1_048_576,
            max_retries=2,
        )
    except SSRFError as exc:
        raise HandoffError(sanitize_error_message(exc), status_code=422) from exc
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        raise HandoffError(f"Notion network error: {sanitize_error_message(exc)}", status_code=502) from exc

    if not (200 <= resp.status < 300):
        detail = sanitize_error_message(resp.body.decode("utf-8", errors="replace")[:300])
        raise HandoffError(f"Notion HTTP {resp.status}: {detail}", status_code=502)

    try:
        res = json.loads(resp.body.decode("utf-8"))
    except ValueError as exc:
        raise HandoffError("Notion returned invalid JSON response", status_code=502) from exc
    if not isinstance(res, dict):
        raise HandoffError("Notion returned invalid JSON response", status_code=502)

    return HandoffReceipt(
        target="notion",
        ok=True,
        draft_id=draft.id,
        external_id=str(res.get("id") or ""),
        publish_mode=publish_mode,
        detail="logged to Notion database",
        delivered_at=_now_iso(),
    )


def handoff_to_webhook(
    draft: ClipDraftRecord,
    webhook_url: str | None = None,
    signing_secret: str | None = None,
    publish_mode: str = "draft",
) -> HandoffReceipt:
    """POST an approved clip payload (HMAC-SHA256 signed if secret set) to Postiz/n8n/Zapier/social scheduler."""
    _validate_draft_for_handoff(draft, publish_mode)
    url = (webhook_url or os.environ.get("CLIPBOT_WEBHOOK_URL") or "").strip()
    if not url:
        raise HandoffError("webhook_url or CLIPBOT_WEBHOOK_URL is required", status_code=422)

    allow_loopback = webhook_loopback_allowed()
    try:
        validate_and_pin_url(url, allow_http=False, allow_loopback=allow_loopback)
    except SSRFError as exc:
        raise HandoffError(sanitize_error_message(exc), status_code=422) from exc

    body_dict = {
        "event": "clipbot.draft_approved",
        "publish_mode": publish_mode,
        "auto_publish": False,
        "draft": draft.as_dict(),
    }
    raw = json.dumps(body_dict, sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "ClipBot/1.0"}
    secret = (signing_secret or os.environ.get("CLIPBOT_WEBHOOK_SECRET") or "").strip()
    if secret:
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        headers["X-ClipBot-Signature"] = f"sha256={sig}"

    try:
        resp = request_bytes(
            url,
            method="POST",
            headers=headers,
            body=raw,
            allow_http=False,
            allow_loopback=allow_loopback,
            timeout_s=20.0,
            max_bytes=1_048_576,
            max_retries=2,
        )
    except SSRFError as exc:
        raise HandoffError(sanitize_error_message(exc), status_code=422) from exc
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        raise HandoffError(f"Webhook network error: {sanitize_error_message(exc)}", status_code=502) from exc

    if not (200 <= resp.status < 300):
        raise HandoffError(f"Webhook HTTP {resp.status}", status_code=502)

    return HandoffReceipt(
        target="webhook",
        ok=True,
        draft_id=draft.id,
        external_id=None,
        publish_mode=publish_mode,
        detail=f"delivered HTTP {resp.status}",
        delivered_at=_now_iso(),
    )
