"""Niche-specific quote bank generator backed by Claude.

Uses prompt caching: the niche brief / style guide block is cached so re-running
batches in the same niche doesn't repay full input tokens each call.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from anthropic import Anthropic

from .config import Config

MODEL = "claude-opus-4-7"

SYSTEM_BRIEF = """\
You are a writer of short-form social media quotes for a faceless Instagram page.
Your job: produce a JSON array of original quote objects in the requested niche.

Constraints — every quote MUST satisfy:
- ORIGINAL phrasing. Do not quote known authors or recycle viral lines.
- Headline: 1–2 short sentences, max ~120 characters, hits hard.
- Subtitle: 1 sentence that softens, expands, or twists the headline.
  Optional — leave as null if the headline stands alone.
- Tone: punchy, direct, plain English. No emojis. No hashtags. No quotation marks.
- Each quote must be distinct from the others — different angles, different metaphors.

Output format: a JSON array, nothing else. Each item:
{"headline": "...", "subtitle": "..." | null}

Do not include preamble, markdown fences, or commentary — just the JSON array.
"""


@dataclass
class Quote:
    headline: str
    subtitle: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"headline": self.headline, "subtitle": self.subtitle}


def _extract_json_array(text: str) -> list[dict]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON array found in model output: {text[:200]}")
    return json.loads(text[start : end + 1])


def generate(niche: str, count: int, *, tone: str | None = None) -> list[Quote]:
    cfg = Config.load()
    client = Anthropic(api_key=cfg.require_anthropic())

    user_text = (
        f"Niche: {niche}\n"
        f"Count: {count}\n"
        + (f"Additional tone notes: {tone}\n" if tone else "")
        + "Return the JSON array now."
    )

    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=[
            {
                "type": "text",
                "text": SYSTEM_BRIEF,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": user_text}],
    )

    raw = "".join(block.text for block in response.content if getattr(block, "text", None))
    items = _extract_json_array(raw)
    quotes: list[Quote] = []
    for item in items:
        headline = (item.get("headline") or "").strip()
        if not headline:
            continue
        subtitle_raw = item.get("subtitle")
        subtitle = (
            subtitle_raw.strip() if isinstance(subtitle_raw, str) and subtitle_raw.strip() else None
        )
        quotes.append(Quote(headline=headline, subtitle=subtitle))
    return quotes


def save(quotes: list[Quote], path) -> None:
    payload = [q.to_dict() for q in quotes]
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)


def load(path) -> list[Quote]:
    with open(path) as f:
        data = json.load(f)
    return [Quote(headline=q["headline"], subtitle=q.get("subtitle")) for q in data]
