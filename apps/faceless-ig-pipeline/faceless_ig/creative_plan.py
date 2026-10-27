"""Deterministic visual variety without changing source-grounded public copy."""

from __future__ import annotations

from collections import Counter
import hashlib
import json

DEFAULT_TEMPLATE = "photo-headline"
TEMPLATE_IDS = (DEFAULT_TEMPLATE, "split", "framed")
RECENT_TEMPLATE_WINDOW = 30


def _object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def choose_template(page: dict, recent_posts: list[dict], post_id: str) -> str:
    """Balance the last 30 same-page layouts, breaking ties reproducibly.

    An absent creative.templates setting preserves the original template. Rows
    may contain decoded or JSON payloads; legacy layout records count toward the
    original template. Rows without page_id are treated as caller-scoped history.
    Unknown layouts and malformed payloads do not influence rotation.
    """
    config = page.get("creative", {})
    if not isinstance(config, dict):
        raise ValueError("page.creative must be an object")
    templates = config.get("templates", [DEFAULT_TEMPLATE])
    if (not isinstance(templates, list) or not templates or len(templates) > len(TEMPLATE_IDS)
            or any(not isinstance(t, str) or t not in TEMPLATE_IDS for t in templates)
            or len(set(templates)) != len(templates)):
        raise ValueError("creative.templates must be a nonempty unique list of supported template IDs")
    if not isinstance(post_id, str) or not post_id:
        raise ValueError("post_id must be a nonempty string")
    history = []
    for row in recent_posts:
        if not isinstance(row, dict) or (row.get("page_id") and row["page_id"] != page.get("id")):
            continue
        payload = _object(row.get("payload", row))
        layout = _object(payload.get("layout"))
        template = layout.get("template_id", DEFAULT_TEMPLATE) if layout else payload.get("template_id")
        if template not in templates:
            continue
        at = str(row.get("created_at") or row.get("slot") or row.get("updated_at") or "")
        history.append((at, str(row.get("id", "")), template))
    history.sort(key=lambda item: (item[0], item[1]), reverse=True)
    recent = [item[2] for item in history[:RECENT_TEMPLATE_WINDOW]]
    counts = Counter(recent)

    def rank(template):
        last_use = recent.index(template) if template in recent else len(recent) + 1
        stable = hashlib.sha256(f"{page.get('id', '')}\0{post_id}\0{template}".encode()).digest()
        return counts[template], -last_use, stable

    return min(templates, key=rank)
