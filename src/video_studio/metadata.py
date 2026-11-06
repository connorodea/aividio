"""Upload metadata for a finished job: metadata.json (title, description, hashtags) and cover.jpg.

The text comes from one short call to the configured script LLM, or from a deterministic fallback that only
quotes the script (title from the script title, description from its first sentences, hashtags from its search
terms), so it works fully offline. Medical videos never use the LLM: their description quotes the fact-checked
script and the research disclaimer and sources, nothing else. LLM text is also held to the research content rules
and may not add a number the script does not state; a reply that breaks a rule is dropped for the fallback.

The cover is a frame of the video (the first scene's visual, or a caption-free moment of an uploaded video) with
the title drawn in the template's caption font inside the Shorts safe zone.
"""

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageOps

from video_studio.config import Settings
from video_studio.render import RenderError, _ffmpeg, _hex_rgba, _load_font, _wrap
from video_studio.timeline import CaptionStyle, Timeline

log = logging.getLogger(__name__)

TITLE_MAX = 100
DESCRIPTION_MAX = 5000
MIN_HASHTAGS, MAX_HASHTAGS = 3, 8
# Fractions of the frame kept clear of the Shorts/Reels/TikTok interface: top bar, right-hand action buttons
# (mirrored on the left so the title stays centred), bottom caption and channel row.
SAFE_ZONE = {"left": 0.14, "top": 0.12, "right": 0.14, "bottom": 0.25}
_PAD_TAGS = ("shorts", "video", "clip")
_STOP = frozenset(
    "a an and are as at be but by for from has have how in into is it its of on or that the their this to was "
    "what when where which who why will with you your our not can do does just more most than then them they "
    "about over under after before here there need know make makes made like really very every first second "
    "third thing things people matters".split()
)
_HASHTAG = re.compile(r"^#\w{2,30}$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_LLM_TIMEOUT_S = 30.0
_SYSTEM_PROMPT = (
    "You write upload metadata for a vertical short-form video from its narration script. Return strict JSON with "
    'this exact shape: {"title": str, "description": str, "hashtags": [str]}. "title": a scroll-stopping hook of '
    'at most 90 characters, no hashtags. "description": 1-3 plain sentences that only restate what the script '
    'says: no new facts, numbers, claims, promises or advice. "hashtags": 3-8 single-word hashtags starting with '
    "#, relevant to the script. Return JSON only, without markdown fences or any other text."
)


@dataclass(frozen=True)
class Source:
    """What the metadata is written from: the script (or an upload's transcript) and its context."""

    title: str
    sentences: list[str]
    search_terms: list[str]
    medical: bool
    research_description: str | None = None


class Rejected(Exception):
    """The LLM reply was unusable or broke a content rule."""


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def _clip(text: str, limit: int) -> str:
    """At most `limit` characters, cut at a word boundary."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(",;:-") + "…"


def _tag(word: str) -> str | None:
    core = re.sub(r"[^\w]", "", word, flags=re.UNICODE).lower()
    tag = f"#{core[:30]}"
    return tag if _HASHTAG.match(tag) and not core.isdigit() else None


def hashtags_from(terms: list[str], title: str, sentences: list[str], medical: bool) -> list[str]:
    """3-8 hashtags: words from the search terms and the title; the script's longer words only when those give
    fewer than 3; then neutral tags."""
    from video_studio.research.rules import sentence_violations

    out: list[str] = []
    for texts, min_len in (([*terms, title], 4), (sentences, 6)):
        for word in " ".join(texts).split():
            if len(out) >= (MAX_HASHTAGS if min_len == 4 else MIN_HASHTAGS):
                break
            tag = _tag(word)
            if not tag or tag[1:] in _STOP or len(tag) < min_len or tag in out:
                continue
            if medical and sentence_violations(tag[1:]):
                continue
            out.append(tag)
    for pad in _PAD_TAGS:
        if len(out) >= MIN_HASHTAGS:
            break
        if f"#{pad}" not in out:
            out.append(f"#{pad}")
    return out


def fallback_metadata(src: Source) -> dict:
    """Deterministic metadata that only quotes the script."""
    title = _clip(src.title or (src.sentences[0] if src.sentences else "") or "Untitled video", TITLE_MAX)
    quoted, used = [], 0
    for s in src.sentences:
        if quoted and used + len(s) > 280:
            break
        quoted.append(s.strip())
        used += len(s)
    description = " ".join(quoted) or title
    if src.research_description:
        # The research disclaimer, regulatory status and sources, as already written for the fact-checked video.
        description = f"{description}\n\n{src.research_description.strip()}"
    return {
        "title": title,
        "description": description[:DESCRIPTION_MAX],
        "hashtags": hashtags_from(src.search_terms, src.title, src.sentences, src.medical),
    }


def _llm_target(settings: Settings) -> tuple[str, str, str, str] | None:
    """(base url, key, model, label) of the script LLM, or None when none is configured."""
    if settings.script_provider == "openrouter" and settings.openrouter_api_key:
        return "https://openrouter.ai/api/v1", settings.openrouter_api_key, settings.openrouter_model, "openrouter"
    if settings.script_provider == "openai_compatible" and settings.llm_base_url and settings.llm_model:
        return settings.llm_base_url, settings.llm_api_key, settings.llm_model, "openai_compatible"
    return None


def _unfence(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        s = s[: s.rfind("```")] if "```" in s else s
    return s.strip()


def check_llm_metadata(data: object, src: Source) -> dict:
    """Validate and clean an LLM reply; raise Rejected if it is malformed or adds what the script does not say."""
    from video_studio.research import unresearched_medical
    from video_studio.research.rules import claim_numbers, numbers_in, sentence_violations

    if not isinstance(data, dict):
        raise Rejected("reply is not a JSON object")
    title, description, tags = data.get("title"), data.get("description"), data.get("hashtags")
    if not isinstance(title, str) or not title.strip():
        raise Rejected("no title")
    if not isinstance(description, str) or not description.strip():
        raise Rejected("no description")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise Rejected("hashtags is not a list of strings")
    title = _clip(title.replace("#", " "), TITLE_MAX)
    description = " ".join(description.split())[:DESCRIPTION_MAX]
    clean: list[str] = []
    for t in tags:
        tag = _tag(t.strip().lstrip("#"))
        if tag and tag not in clean:
            clean.append(tag)
    clean = clean[:MAX_HASHTAGS]
    if len(clean) < MIN_HASHTAGS:
        raise Rejected(f"{len(clean)} usable hashtags, need {MIN_HASHTAGS}")
    script_text = " ".join([src.title, *src.sentences])
    for where, text in (("title", title), ("description", description), ("hashtags", " ".join(clean))):
        if found := sentence_violations(text):
            raise Rejected(f"{where}: {found[0][0]} ({found[0][1]!r})")
        if extra := numbers_in(text) - claim_numbers(script_text):
            raise Rejected(f"{where}: number not in the script ({', '.join(sorted(extra))})")
        if why := unresearched_medical([text]):
            raise Rejected(f"{where}: medical content the script was not checked for ({why})")
    return {"title": title, "description": description, "hashtags": clean}


def llm_metadata(src: Source, settings: Settings, client: httpx.Client | None = None) -> tuple[dict, dict]:
    """One chat call. Returns (metadata, usage); raises Rejected for any failure so the caller falls back."""
    target = _llm_target(settings)
    if target is None:
        raise Rejected("no script LLM configured")
    base_url, key, model, label = target
    script = "\n".join(src.sentences)
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": f"Working title: {src.title}\n\nScript:\n{script}"},
    ]
    headers = {"X-Title": "Video Studio", **({"Authorization": f"Bearer {key}"} if key else {})}
    body = {"model": model, "messages": messages, "response_format": {"type": "json_object"}}
    if label == "openrouter":
        body["usage"] = {"include": True}
    t0 = time.monotonic()
    own = client is None
    http = client or httpx.Client()
    try:
        resp = http.post(f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=body, timeout=_LLM_TIMEOUT_S)
    except httpx.RequestError as exc:
        raise Rejected(f"{label} request failed: {type(exc).__name__}") from exc
    finally:
        if own:
            http.close()
    if resp.is_error:
        raise Rejected(f"{label} responded with HTTP {resp.status_code}")
    try:
        reply = resp.json()
        content = reply["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise Rejected(f"{label} response had no message content") from exc
    raw_usage = reply.get("usage") or {}
    usage = {
        "provider": label,
        "model": model,
        "prompt_tokens": int(raw_usage.get("prompt_tokens") or 0),
        "completion_tokens": int(raw_usage.get("completion_tokens") or 0),
        "cost_usd": float(raw_usage.get("cost") or 0.0),
        "seconds": round(time.monotonic() - t0, 2),
    }
    if not isinstance(content, str) or not content.strip():
        raise Rejected(f"{label} returned empty content")
    try:
        data = json.loads(_unfence(content))
    except ValueError as exc:
        raise Rejected("reply is not valid JSON") from exc
    return check_llm_metadata(data, src), usage


def build_metadata(src: Source, settings: Settings, client: httpx.Client | None = None) -> dict:
    """metadata.json content: the LLM's when one is configured and its reply passes the rules, else the fallback."""
    base = fallback_metadata(src)
    if src.medical:
        return {**base, "source": "fallback", "medical": True, "note": "medical: quotes the fact-checked script"}
    if settings.metadata_llm == "off" or settings.metadata_max_usd_per_job <= 0 or _llm_target(settings) is None:
        return {**base, "source": "fallback", "medical": False}
    try:
        meta, usage = llm_metadata(src, settings, client)
    except Rejected as exc:
        log.warning("metadata: LLM reply not used (%s); using the fallback", exc)
        return {**base, "source": "fallback", "medical": False, "llm_rejected": str(exc)}
    if usage["cost_usd"] > settings.metadata_max_usd_per_job:
        log.warning(
            "metadata: LLM call cost $%.4f, over the $%.2f cap", usage["cost_usd"], settings.metadata_max_usd_per_job
        )
    return {**meta, "source": "llm", "medical": False, "usage": usage}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(" ".join(text.split())) if s.strip()]


def source_for(job_dir: Path, tl: Timeline) -> Source:
    """The text of a finished job: its script, or for an uploaded video the spoken words from its captions."""
    from video_studio.research import unresearched_medical

    verify = job_dir / "verify.json"
    summary = json.loads(verify.read_text()) if verify.is_file() else {}
    script_path = job_dir / "script.json"
    if script_path.is_file():
        raw = json.loads(script_path.read_text())
        title, sentences, terms = (
            raw.get("title") or "",
            list(raw.get("sentences") or []),
            raw.get("search_terms") or [],
        )
    else:
        title, terms = summary.get("title") or "", []
        sentences = _sentences(" ".join(c.text for c in tl.captions()))
    researched = (job_dir / "research.json").is_file()
    description_txt = job_dir / "description.txt"
    research_description = None
    if researched and description_txt.is_file():
        # Drop its first line: description() repeats the title there.
        research_description = description_txt.read_text().split("\n", 1)[-1].strip() or None
    medical = researched or bool(unresearched_medical([title, *sentences, *terms]))
    return Source(title, sentences, list(terms), medical, research_description)


def _frame_time_ms(tl: Timeline) -> int:
    """A moment of the video with no caption or card on screen (burned-in text would clash with the title)."""
    covered = sorted((i.start_ms, i.start_ms + i.duration_ms) for i in [*tl.captions(), *tl.cards()])
    t = 0
    for start, end in covered:
        if start > t + 100:
            break
        t = max(t, end + 1)
    return t + 50 if t + 100 < tl.duration_ms else tl.duration_ms // 2


def _grab(video: Path, at_ms: int, timeout_s: float = 60) -> Image.Image:
    for t in (at_ms, 0):
        proc = subprocess.run(
            [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{t / 1000:.3f}", "-i", str(video),
             "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"],
            capture_output=True,
            timeout=timeout_s,
        )  # fmt: skip
        if proc.returncode == 0 and proc.stdout:
            import io

            return Image.open(io.BytesIO(proc.stdout)).convert("RGB")
    raise RenderError(f"could not read a cover frame from {video.name}")


def cover_frame(job_dir: Path, tl: Timeline) -> tuple[Image.Image, str]:
    """The background: the first scene's own visual (no captions on it), or a caption-free frame of the output."""
    first = tl.visuals()[0] if tl.visuals() else None
    asset = tl.asset(first.asset_id) if first else None
    if asset is not None and asset.path != "output.mp4" and (job_dir / asset.path).is_file():
        path = job_dir / asset.path
        if asset.kind == "image":
            with Image.open(path) as img:
                return img.convert("RGB"), asset.id
        return _grab(path, 500), asset.id
    at = _frame_time_ms(tl)
    return _grab(job_dir / "output.mp4", at), f"output.mp4@{at}ms"


def safe_box(width: int, height: int) -> tuple[int, int, int, int]:
    return (
        round(width * SAFE_ZONE["left"]),
        round(height * SAFE_ZONE["top"]),
        round(width * (1 - SAFE_ZONE["right"])),
        round(height * (1 - SAFE_ZONE["bottom"])),
    )


def render_cover(
    background: Image.Image, title: str, style: CaptionStyle, width: int, height: int, out: Path, font_path=None
) -> dict:
    """Draw the title on the frame inside the safe zone and save a JPEG. Returns where the text went."""
    frame = ImageOps.fit(background.convert("RGB"), (width, height), Image.Resampling.LANCZOS)
    left, top, right, bottom = safe_box(width, height)
    max_w, max_h = right - left, bottom - top
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    size = min(round(style.font_size * 1.5 * width / 1080), 150)
    while True:
        font = _load_font(font_path, size)
        stroke = max(2, round(max(style.stroke_width, 4) * size / max(style.font_size, 1)))
        lines = _wrap(title, font, max_w - 2 * stroke, probe)
        line_h = round(size * 1.18)
        text_w = max(probe.textlength(line, font=font) for line in lines) + 2 * stroke
        pad = size // 3
        box_w, box_h = text_w + 2 * pad, line_h * len(lines) + 2 * pad
        if (box_w <= max_w and box_h <= max_h * 0.6 and len(lines) <= 5) or size <= 28:
            break
        size -= 4
    box_w, box_h = min(box_w, max_w), min(box_h, max_h)
    x0 = left + (max_w - box_w) / 2
    y0 = min(max(round(height * 0.36 - box_h / 2), top), bottom - box_h)
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=pad, fill=_hex_rgba(style.box_color or "#000000A0"))
    for i, line in enumerate(lines):
        lw = draw.textlength(line, font=font)
        draw.text(
            (x0 + (box_w - lw) / 2, y0 + pad + i * line_h),
            line,
            font=font,
            fill=_hex_rgba(style.text_color),
            stroke_width=stroke,
            stroke_fill=_hex_rgba(style.stroke_color),
        )
    composed = Image.alpha_composite(frame.convert("RGBA"), layer).convert("RGB")
    tmp = out.with_name(out.name + ".tmp")
    composed.save(tmp, format="JPEG", quality=90)
    os.replace(tmp, out)
    return {
        "width": width,
        "height": height,
        "text_box": [round(x0), round(y0), round(x0 + box_w), round(y0 + box_h)],
        "safe_zone": list(safe_box(width, height)),
        "font": Path(getattr(font, "path", "") or "").name,
        "font_size": size,
        "lines": lines,
    }


def write_bundle(job_dir: Path, settings: Settings, client: httpx.Client | None = None) -> dict:
    """Write metadata.json and cover.jpg for a finished job (resumable: a retry never repeats the LLM call)."""
    from video_studio.effects import font_path

    tl = Timeline.model_validate_json((job_dir / "timeline.json").read_text())
    meta_path, cover_path = job_dir / "metadata.json", job_dir / "cover.jpg"
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text())
    else:
        meta = build_metadata(source_for(job_dir, tl), settings, client)
        _write_json(meta_path, meta)
    if not cover_path.is_file() or "cover" not in meta:
        background, frame = cover_frame(job_dir, tl)
        info = render_cover(
            background,
            meta["title"],
            tl.caption_style,
            tl.width,
            tl.height,
            cover_path,
            font_path(tl.effects, settings.effects_dir),
        )
        meta = {**meta, "cover": {"file": "cover.jpg", "frame": frame, **info}}
        _write_json(meta_path, meta)
    usage = meta.get("usage") or {}
    return {"title": meta["title"], "source": meta["source"], **({"cost_usd": usage["cost_usd"]} if usage else {})}
