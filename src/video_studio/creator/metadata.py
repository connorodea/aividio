"""Ground packaging in the words spoken; opinion is never upgraded to a scientific claim."""

from __future__ import annotations

import html
import re
from pathlib import Path

from video_studio.clips import make_title


def transcript_text(transcript: dict, start_ms: int = 0, end_ms: int | None = None) -> str:
    words = transcript.get("words", [])
    return " ".join(
        str(word["text"]).strip()
        for word in words
        if word["end_ms"] > start_ms and (end_ms is None or word["start_ms"] < end_ms)
    ).strip()


def packaging(text: str, *, display_name: str, topic: str | None = None) -> dict:
    if not text.strip():
        raise ValueError("a publication needs a nonempty transcript")
    # Reuse the host application's deterministic title helper; it quotes the opening rather than inventing a claim.
    title = " ".join(topic.split())[:90] if topic else make_title(text)
    title = title.replace("<", "").replace(">", "").strip()
    excerpt = text if len(text) <= 1300 else text[:1297].rsplit(" ", 1)[0] + "…"
    excerpt = excerpt.replace("<", "").replace(">", "")
    tags: list[str] = []
    patterns = [
        (r"\b(ai|artificial intelligence|llm|language model|agents?)\b", "AI"),
        (r"\b(machine learning|neural|training data|embeddings?|ml)\b", "MachineLearning"),
        (r"\b(spirit\w*|meditat\w*|consciousness|awakening|awareness)\b", "Spirituality"),
    ]
    for pattern, tag in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            tags.append(tag)
    hashtags = " ".join(f"#{tag}" for tag in tags)
    description = f"{title}\n\n{display_name} — from the recording:\n\n{excerpt}"
    if hashtags:
        description += f"\n\n{hashtags}"
    short_content = f"{title}\n\n{hashtags}".strip()
    return {"title": title, "description": description, "short_content": short_content, "tags": tags, "text": text}


def write_review(directory: Path, manifest: dict) -> Path:
    sections = []
    for asset in manifest["assets"]:
        # These names are fixed by the workflow, never arbitrary source filenames or remote URLs.
        filename = html.escape(asset["file"], quote=True)
        sections.append(
            f"<article><h2>{html.escape(asset['title'])}</h2>"
            f'<video controls preload="metadata" src="{filename}"></video>'
            f"<p>{html.escape(asset['description']).replace(chr(10), '<br>')}</p>"
            f"<small>{html.escape(asset['kind'])} · {asset['qa']['duration_seconds']:.1f} seconds</small></article>"
        )
    path = directory / "review.html"
    path.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>Creator recording</title><style>'
        "body{font:17px system-ui;max-width:920px;margin:40px auto;padding:0 20px;background:#10252d;color:#e8f4f6}"
        "video{max-width:100%;max-height:70vh;background:#000}article{padding:24px 0;border-bottom:1px solid #477}"
        "small{color:#90d9db}p{line-height:1.6}</style><h1>Ready to share</h1>"
        "<p>Original footage, editable titles, and separate versions for your channels.</p>"
        + "".join(sections)
        + "</html>",
        encoding="utf-8",
    )
    return path
