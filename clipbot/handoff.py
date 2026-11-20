"""Handoff Bot: logs APPROVED draft clips to Notion or a signed social-scheduler webhook.

Guardrail: refuses any clip whose status is not `'approved'` or `'handed_off'`, and defaults
`publish_mode='draft'` so downstream schedulers never auto-publish without human sign-off.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime

from .models import ClipDraftRecord, HandoffReceipt


class HandoffError(RuntimeError):
    """Raised when a handoff guardrail or remote call fails."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def handoff_to_notion(
    draft: ClipDraftRecord,
    database_id: str | None = None,
    notion_token: str | None = None,
    publish_mode: str = "draft",
) -> HandoffReceipt:
    """Create a Notion database page logging the approved clip asset, virality score, and verbatim quote."""
    if draft.status not in ("approved", "handed_off"):
        raise HandoffError(f"clip {draft.id} is {draft.status!r}; approve the draft before handoff")
    token = (notion_token or os.environ.get("NOTION_API_KEY") or "").strip()
    db_id = (database_id or os.environ.get("NOTION_DATABASE_ID") or "").strip()
    if not token or not db_id:
        raise HandoffError("NOTION_API_KEY and NOTION_DATABASE_ID are required for Notion handoff")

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
    req = urllib.request.Request(
        "https://api.notion.com/v1/pages",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise HandoffError(f"Notion HTTP {exc.code}: {detail}") from exc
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
    if draft.status not in ("approved", "handed_off"):
        raise HandoffError(f"clip {draft.id} is {draft.status!r}; approve the draft before handoff")
    url = (webhook_url or os.environ.get("CLIPBOT_WEBHOOK_URL") or "").strip()
    if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise HandoffError("webhook_url must use https:// (or localhost for local testing)")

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

    req = urllib.request.Request(url, data=raw, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        raise HandoffError(f"Webhook HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise HandoffError(f"Webhook network error: {exc.reason}") from exc

    return HandoffReceipt(
        target="webhook",
        ok=200 <= code < 300,
        draft_id=draft.id,
        external_id=None,
        publish_mode=publish_mode,
        detail=f"delivered HTTP {code}",
        delivered_at=_now_iso(),
    )
