"""Free public search-traffic tools: script generator, hook generator, 9:16 safe-zone checker,
and lossless SRT/WebVTT subtitle converter (task 09-005).

All tools run with zero login and zero paid LLM keys via deterministic offline generators
(with optional pluggable LLM callbacks and automatic offline fallback), enforce anonymous
IPv4 + /64 IPv6 token-bucket rate limits, block third-party platform downloader/rip URLs per
docs/MEDIA_RIGHTS.md, and support 404-isolated promotion into authenticated tenant workspaces.
"""

from __future__ import annotations

import hashlib
import html
import io
import ipaddress
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio import captions, ratelimit, render, templates
from video_studio.ratelimit import Limit, Verdict

SAFE_ZONE_CANVAS_W = 1080
SAFE_ZONE_CANVAS_H = 1920
MAX_SAFE_ZONE_IMAGE_BYTES = 10 * 1024 * 1024
MAX_SAFE_ZONE_IMAGE_PIXELS = 32_000_000
MAX_SUBTITLE_BYTES = 512 * 1024

PlatformId = Literal["tiktok", "youtube_shorts", "instagram_reels"]
SubtitleFormat = Literal["srt", "vtt"]
ToolKind = Literal["script", "hooks", "safe_zone", "subtitles"]
PublicToolSlug = Literal[
    "script-generator",
    "hook-generator",
    "safe-zone-checker",
    "srt-vtt-converter",
]
HookAngle = Literal[
    "curiosity_gap",
    "contrarian",
    "quantified_proof",
    "mistake_warning",
    "story_open",
]

HOOK_ANGLES: tuple[HookAngle, ...] = (
    "curiosity_gap",
    "contrarian",
    "quantified_proof",
    "mistake_warning",
    "story_open",
)

PROHIBITED_MEDIA_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "tiktok.com",
    "instagram.com",
    "instagr.am",
    "twitter.com",
    "x.com",
    "t.co",
    "vimeo.com",
    "twitch.tv",
    "reddit.com",
    "redd.it",
    "facebook.com",
    "fb.watch",
)

DEFAULT_PUBLIC_TOOL_LIMITS: dict[str, Limit] = {
    "catalog": Limit(capacity=60, refill_per_s=1.0),
    "pages": Limit(capacity=60, refill_per_s=1.0),
    "script": Limit(capacity=15, refill_per_s=0.25),
    "hooks": Limit(capacity=20, refill_per_s=0.35),
    "safe_zone": Limit(capacity=20, refill_per_s=0.35),
    "subtitles": Limit(capacity=30, refill_per_s=0.5),
}

PUBLIC_TOOL_PAGES: tuple[dict[str, Any], ...] = (
    {
        "slug": "script-generator",
        "tool_kind": "script",
        "title": "Free Short-Form Video Script Generator",
        "description": (
            "Generate structured 9:16 hook, body, and CTA video scripts with visual cues "
            "and pacing estimates. Works offline with no login required."
        ),
        "page_path": "/tools/script-generator",
        "api_path": "/v1/public-tools/script",
        "method": "POST",
        "auth_required": False,
    },
    {
        "slug": "hook-generator",
        "tool_kind": "hooks",
        "title": "Free Viral Video Hook Generator",
        "description": (
            "Create multi-angle 3-second opening hooks (curiosity gap, contrarian, quantified proof, "
            "mistake warning, story open) with no login required."
        ),
        "page_path": "/tools/hook-generator",
        "api_path": "/v1/public-tools/hooks",
        "method": "POST",
        "auth_required": False,
    },
    {
        "slug": "safe-zone-checker",
        "tool_kind": "safe_zone",
        "title": "Free 9:16 Safe-Zone Checker (TikTok, Shorts, Reels)",
        "description": (
            "Check caption boxes and 9:16 video frames against TikTok, YouTube Shorts, and "
            "Instagram Reels UI chrome, and download an annotated 1080x1920 PNG guide."
        ),
        "page_path": "/tools/safe-zone-checker",
        "api_path": "/v1/public-tools/safe-zone/check",
        "method": "POST",
        "auth_required": False,
    },
    {
        "slug": "srt-vtt-converter",
        "tool_kind": "subtitles",
        "title": "Free Lossless SRT to WebVTT Converter",
        "description": (
            "Validate monotonic timestamps and losslessly convert subtitles between SubRip (.srt) "
            "and WebVTT (.vtt) with no login required."
        ),
        "page_path": "/tools/srt-vtt-converter",
        "api_path": "/v1/public-tools/subtitles/convert",
        "method": "POST",
        "auth_required": False,
    },
)
_PUBLIC_TOOL_BY_SLUG: dict[str, dict[str, Any]] = {item["slug"]: item for item in PUBLIC_TOOL_PAGES}
_PROHIBITED_SLUG_RE = re.compile(
    r"(?:^|[-_])(?:download(?:er)?|rip(?:per)?|scrap(?:e|er)|yt-?dlp|youtube-?dl|video-?saver|savefrom|cobalt)(?:$|[-_])",
    re.IGNORECASE,
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SECRET_SCRUB_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{6,}|\bghp_[A-Za-z0-9]{6,}|\bgithub_pat_[A-Za-z0-9_]{6,}|"
    r"\bAKIA[0-9A-Z]{12,}|\bwhsec_[A-Za-z0-9_-]{6,}|\b(?i:bearer)\s+[A-Za-z0-9._~+/=-]{6,})"
)
_URL_CANDIDATE_RE = re.compile(
    r"(?:https?://[^\s<>'\"]+|"
    r"\b(?:www\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com|tiktok\.com|vm\.tiktok\.com|"
    r"instagram\.com|instagr\.am|twitter\.com|x\.com|t\.co|vimeo\.com|twitch\.tv|clips\.twitch\.tv|"
    r"reddit\.com|redd\.it|v\.redd\.it|facebook\.com|fb\.watch)(?:/[^\s<>'\"]*)?)",
    re.IGNORECASE,
)
_PROHIBITED_ACTION_RE = re.compile(
    r"(?:\byt-dlp\b|\byoutube-dl\b|\bdownload_video\b|\brip_audio\b|\bscrape_reels\b|"
    r"\b(?:download|rip|scrape|steal)\s+(?:video|audio|reel|reels|short|shorts|tiktok|youtube)\b|"
    r"^(?:download|rip|scrape)(?:_|$))",
    re.IGNORECASE,
)


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _scrub_secrets(text: str) -> str:
    if not text:
        return ""
    return _SECRET_SCRUB_RE.sub("[REDACTED]", str(text))


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class PublicToolError(ValueError):
    """Base validation or domain error for public search-traffic tools (HTTP 422)."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        if status_code is not None:
            self.status_code = status_code
        super().__init__(_scrub_secrets(message))


class PublicToolRateLimitError(PublicToolError):
    """Raised when an anonymous IPv4 or /64 IPv6 client exceeds tool burst/rate limits (HTTP 429)."""

    status_code: int = 429

    def __init__(self, message: str, *, retry_after_s: int) -> None:
        self.retry_after_s = max(1, int(retry_after_s))
        super().__init__(message, status_code=429)


class ProhibitedMediaSourceError(PublicToolError):
    """Raised when an input attempts third-party platform media downloading or scraping (HTTP 422)."""

    status_code: int = 422


class PublicToolNotFoundError(PublicToolError):
    """Raised when a saved workspace tool artifact is missing or belongs to another tenant (HTTP 404)."""

    status_code: int = 404


class _ToolBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            for err in exc.errors():
                cause = err.get("ctx", {}).get("error")
                if isinstance(cause, PublicToolError):
                    raise cause from None
            raise PublicToolError(_scrub_secrets(str(exc))) from None


# ---------------------------------------------------------------------------
# Guardrails: Tenant ID, Platform Downloader Ban & Per-IP Rate Limiter
# ---------------------------------------------------------------------------


def validate_tenant_id(tenant_id: str) -> str:
    """Validate a safe non-empty tenant identifier with zero path traversal or whitespace."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise PublicToolError("tenant_id must be a non-empty string")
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
        raise PublicToolError("invalid tenant_id")
    return tenant_id


def _is_prohibited_host(hostname: str) -> str | None:
    host = hostname.strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    for domain in PROHIBITED_MEDIA_DOMAINS:
        if host == domain or host.endswith(f".{domain}"):
            return domain
    return None


def guard_no_platform_downloader(text_or_url: Any, *, action: str | None = None) -> None:
    """Block third-party platform URLs and rip/download actions per docs/MEDIA_RIGHTS.md."""
    if action is not None:
        act = str(action).strip()
        if _PROHIBITED_ACTION_RE.search(act):
            raise ProhibitedMediaSourceError(
                f"Prohibited action {act!r}: third-party copyrighted media downloading or scraping "
                "is forbidden per docs/MEDIA_RIGHTS.md."
            )

    if text_or_url is None:
        return
    if isinstance(text_or_url, Mapping):
        for k, v in text_or_url.items():
            guard_no_platform_downloader(k)
            guard_no_platform_downloader(v)
        return
    if isinstance(text_or_url, (list, tuple, set, frozenset)):
        for item in text_or_url:
            guard_no_platform_downloader(item)
        return
    if not isinstance(text_or_url, str):
        return

    text = text_or_url.strip()
    if not text:
        return

    if _PROHIBITED_ACTION_RE.search(text):
        raise ProhibitedMediaSourceError(
            "Third-party copyrighted media downloading, ripping, or scraping is forbidden per docs/MEDIA_RIGHTS.md."
        )

    for match in _URL_CANDIDATE_RE.finditer(text):
        raw_url = match.group(0)
        parsed = urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
        matched_domain = _is_prohibited_host(parsed.hostname or "")
        if matched_domain is not None:
            raise ProhibitedMediaSourceError(
                f"URL from {matched_domain} is rejected: third-party copyrighted media downloading "
                "or scraping is forbidden per docs/MEDIA_RIGHTS.md."
            )


def normalize_client_ip_bucket(client_ip: str) -> str:
    """Normalize IPv4 to /32 host and IPv6 to /64 network prefix for abuse-resistant bucketing."""
    if not isinstance(client_ip, str) or not client_ip.strip():
        raise PublicToolError("client_ip must be a valid IPv4 or IPv6 address")
    raw = client_ip.strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise PublicToolError(f"invalid client_ip address: {raw!r}") from exc

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return f"v4:{addr.ipv4_mapped}"
    if isinstance(addr, ipaddress.IPv4Address):
        return f"v4:{addr}"
    net64 = ipaddress.IPv6Network((addr, 64), strict=False)
    return f"v6:{net64.with_prefixlen}"


class PublicIpRateLimiter:
    """Bounded LRU anonymous rate limiter grouping IPv4 hosts and /64 IPv6 prefixes."""

    def __init__(
        self,
        *,
        backend: ratelimit.RateLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        limits: Mapping[str, Limit] | None = None,
        max_buckets: int = 10_000,
    ) -> None:
        if max_buckets < 1:
            raise PublicToolError("max_buckets must be >= 1")
        self._limiter: ratelimit.RateLimiter = (
            backend if backend is not None else ratelimit.MemoryRateLimiter(clock=clock)
        )
        self._limits: dict[str, Limit] = {**DEFAULT_PUBLIC_TOOL_LIMITS, **(dict(limits) if limits else {})}
        self._max_buckets = int(max_buckets)
        self._lru: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def bucket_count(self) -> int:
        with self._lock:
            return len(self._lru)

    def _evict_from_memory_backend(self, full_key: str) -> None:
        if isinstance(self._limiter, ratelimit.MemoryRateLimiter):
            with self._limiter._lock:
                self._limiter._tokens.pop(full_key, None)
                self._limiter._ts.pop(full_key, None)

    def enforce(self, client_ip: str, tool: str, *, cost: int = 1) -> Verdict:
        """Charge `cost` tokens against the normalized IPv4 or /64 IPv6 bucket for `tool`."""
        bucket_ip = normalize_client_ip_bucket(client_ip)
        limit = self._limits.get(tool)
        if limit is None:
            raise PublicToolError(f"unknown public tool {tool!r}")
        full_key = f"pub:{tool}:{bucket_ip}"

        with self._lock:
            if full_key in self._lru:
                self._lru.move_to_end(full_key)
            else:
                while len(self._lru) >= self._max_buckets:
                    oldest_key, _ = self._lru.popitem(last=False)
                    self._evict_from_memory_backend(oldest_key)
                self._lru[full_key] = None

        verdict = self._limiter.hit(full_key, limit, cost=cost)
        if not verdict.allowed:
            retry_s = max(1, verdict.retry_after_s)
            raise PublicToolRateLimitError(
                f"Rate limit exceeded for public tool {tool!r}; retry after {retry_s}s.",
                retry_after_s=retry_s,
            )
        return verdict


def _maybe_rate_limit(
    limiter: PublicIpRateLimiter | None,
    client_ip: str | None,
    tool: ToolKind,
) -> None:
    if limiter is not None and client_ip is not None:
        limiter.enforce(client_ip, tool)
    elif client_ip is not None:
        normalize_client_ip_bucket(client_ip)


# ---------------------------------------------------------------------------
# Tool 1 — Offline-First Short-Form Script Generator
# ---------------------------------------------------------------------------

_TONE_TO_TEMPLATE: dict[str, str] = {
    "bold": "bold",
    "energetic": "bold",
    "cinematic": "cinematic",
    "dramatic": "cinematic",
    "minimal": "minimal",
    "educational": "minimal",
    "calm": "calm",
    "karaoke": "karaoke",
    "vintage-film": "vintage-film",
    "story": "vintage-film",
    "vhs": "vhs",
    "retro": "vhs",
}


def _resolve_template_id(tone: str, template_id: str | None) -> str:
    if template_id is not None:
        if template_id not in templates.TEMPLATES:
            valid = ", ".join(sorted(templates.TEMPLATES))
            raise PublicToolError(f"unknown template_id {template_id!r}; valid ids: {valid}")
        return template_id
    mapped = _TONE_TO_TEMPLATE.get(tone.strip().lower(), templates.DEFAULT_TEMPLATE)
    return mapped if mapped in templates.TEMPLATES else templates.DEFAULT_TEMPLATE


def _clean_topic(topic: str) -> str:
    if not isinstance(topic, str):
        raise PublicToolError("topic must be a string")
    cleaned = " ".join(topic.strip().split())
    if len(cleaned) < 3 or len(cleaned) > 300:
        raise PublicToolError("topic must be between 3 and 300 characters")
    guard_no_platform_downloader(cleaned)
    return cleaned


def _offline_script_scenes(
    topic: str,
    *,
    target_duration_s: int,
    wpm: int,
    audience: str,
) -> list[dict[str, Any]]:
    digest = hashlib.sha256(f"script:{topic}:{target_duration_s}:{audience}".encode()).digest()
    hook_openers = (
        f"Look closely at {topic}—what happens in the first seconds surprises almost everyone.",
        f"Most people misunderstand {topic}, yet one clear mechanism explains the entire system.",
        f"Beneath the surface of {topic} sits an engineering pattern hiding in plain sight.",
    )
    hook_text = hook_openers[digest[0] % len(hook_openers)]

    candidate_beats = [
        (
            f"First, break down the core driver behind {topic} so {audience} can picture the baseline.",
            f"macro wide shot establishing {topic} with crisp directional lighting",
        ),
        (
            "Next, trace how small input shifts amplify into a measurable outcome across every cycle.",
            f"tight close-up diagramming the active mechanism of {topic}",
        ),
        (
            "Notice where friction builds up: once the threshold tips, the system locks into a steady rhythm.",
            "high-contrast side-by-side motion comparison of before and after states",
        ),
        (
            "In real-world tests, isolating that single variable keeps results repeatable under pressure.",
            "clean overhead studio shot showing repeatable measurement markers",
        ),
        (
            "Even subtle environmental changes reshape the curve unless the boundary conditions stay balanced.",
            "slow zoom on fine structural detail with subtle depth of field",
        ),
    ]

    cta_options = (
        f"Save this breakdown of {topic} and follow for the next sixty-second deep dive.",
        f"Try applying this mental model to {topic} today, and share what question we should test next.",
    )
    cta_text = cta_options[digest[1] % len(cta_options)]

    # Select body beat count proportional to target_duration_s (15..180s)
    if target_duration_s <= 22:
        n_body = 1
    elif target_duration_s <= 40:
        n_body = 2
    elif target_duration_s <= 65:
        n_body = 3
    elif target_duration_s <= 95:
        n_body = 4
    else:
        n_body = 5

    raw_scenes: list[tuple[str, str, str]] = [
        ("hook", hook_text, f"dynamic opening frame focused on {topic}"),
    ]
    for idx in range(n_body):
        beat_text, beat_vis = candidate_beats[(idx + digest[2]) % len(candidate_beats)]
        raw_scenes.append(("body", beat_text, beat_vis))
    if target_duration_s > 110:
        raw_scenes.append(
            (
                "body",
                f"Stepping back, every stage of {topic} reinforces the same underlying conservation rule "
                f"that {audience} can verify first-hand.",
                f"panoramic synthesis view tying together each stage of {topic}",
            )
        )
    raw_scenes.append(("cta", cta_text, "clean end-card composition with uncluttered center frame"))

    scenes: list[dict[str, Any]] = []
    for s_idx, (role, spoken, vis) in enumerate(raw_scenes):
        wc = len(spoken.split())
        dur_s = round(max(1.8, (wc / float(wpm)) * 60.0 + 0.45), 2)
        scenes.append(
            {
                "scene_index": s_idx,
                "role": role,
                "spoken_text": spoken,
                "visual_cue": f"[visual: {vis}]",
                "word_count": wc,
                "duration_s": dur_s,
            }
        )
    return scenes


def generate_public_script(
    topic: str,
    *,
    target_duration_s: int = 45,
    tone: str = "bold",
    template_id: str | None = None,
    audience: str = "general creators",
    action: str | None = None,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
    llm_fn: Callable[[dict[str, Any]], dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    """Generate a structured short-form script offline or via pluggable LLM with automatic fallback."""
    guard_no_platform_downloader({"topic": topic, "audience": audience, "tone": tone}, action=action)
    cleaned_topic = _clean_topic(topic)
    if not isinstance(target_duration_s, int) or target_duration_s < 15 or target_duration_s > 180:
        raise PublicToolError("target_duration_s must be an integer between 15 and 180 seconds")

    resolved_tpl_id = _resolve_template_id(tone, template_id)
    tpl = templates.get_template(resolved_tpl_id)
    _maybe_rate_limit(limiter, client_ip, "script")

    mode: Literal["llm", "offline_fallback"] = "offline_fallback"
    fallback_used = False
    fallback_reason: str | None = None
    scenes: list[dict[str, Any]] | None = None

    if llm_fn is not None:
        try:
            raw_resp = llm_fn(
                {
                    "topic": cleaned_topic,
                    "target_duration_s": target_duration_s,
                    "tone": tone,
                    "template": resolved_tpl_id,
                    "audience": audience,
                }
            )
            guard_no_platform_downloader(raw_resp)
            if isinstance(raw_resp, Mapping) and isinstance(raw_resp.get("scenes"), list) and raw_resp["scenes"]:
                parsed_scenes: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_resp["scenes"]):
                    spoken = str(item.get("spoken_text", "")).strip()
                    role = str(item.get("role", "body")).strip()
                    vis_raw = str(item.get("visual_cue", f"[visual: {cleaned_topic}]")).strip()
                    if not spoken:
                        continue
                    vis = vis_raw if vis_raw.startswith("[visual:") else f"[visual: {vis_raw}]"
                    wc = len(spoken.split())
                    dur_s = round(max(1.5, (wc / float(tpl.tts_words_per_minute)) * 60.0 + 0.4), 2)
                    parsed_scenes.append(
                        {
                            "scene_index": idx,
                            "role": role,
                            "spoken_text": spoken,
                            "visual_cue": vis,
                            "word_count": wc,
                            "duration_s": dur_s,
                        }
                    )
                if len(parsed_scenes) >= 2:
                    scenes = parsed_scenes
                    mode = "llm"
            if scenes is None:
                fallback_used = True
                fallback_reason = "llm_returned_empty_or_invalid_scenes"
        except ProhibitedMediaSourceError:
            raise
        except Exception as exc:
            fallback_used = True
            fallback_reason = _scrub_secrets(f"llm_error:{type(exc).__name__}")

    if scenes is None:
        scenes = _offline_script_scenes(
            cleaned_topic,
            target_duration_s=target_duration_s,
            wpm=tpl.tts_words_per_minute,
            audience=audience.strip() or "general creators",
        )

    formatted_blocks = [f"{sc['visual_cue']}\n{sc['spoken_text']}" for sc in scenes]
    formatted_script = "\n\n".join(formatted_blocks)
    total_words = sum(int(sc["word_count"]) for sc in scenes)
    est_duration_s = round(sum(float(sc["duration_s"]) for sc in scenes), 2)

    all_spoken = " ".join(sc["spoken_text"] for sc in scenes)
    preview_cues = captions.cues_for_sentence(
        all_spoken,
        0,
        max(1000, round(est_duration_s * 1000)),
        max_words=tpl.words_per_caption,
    )

    return {
        "tool": "script_generator",
        "mode": mode,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "topic": cleaned_topic,
        "audience": audience,
        "tone": tone,
        "template": resolved_tpl_id,
        "target_duration_s": target_duration_s,
        "estimated_duration_s": est_duration_s,
        "word_count": total_words,
        "scenes": scenes,
        "formatted_script": formatted_script,
        "caption_cue_count": len(preview_cues),
    }


# ---------------------------------------------------------------------------
# Tool 2 — Viral Hook Generator
# ---------------------------------------------------------------------------


def _short_subject(topic: str, max_words: int = 4) -> str:
    tokens = [w.strip(".,:;!?\"'()[]{}") for w in topic.split()]
    stop = {"how", "why", "what", "when", "where", "the", "a", "an", "to", "in", "of", "for"}
    core = [t for t in tokens if t and t.lower() not in stop]
    chosen = (core if len(core) >= 2 else [t for t in tokens if t])[:max_words]
    return " ".join(chosen) if chosen else "this system"


def _offline_hook_for_angle(subject: str, angle: HookAngle, variant: int) -> tuple[str, str]:
    templates_by_angle: dict[HookAngle, tuple[tuple[str, str], ...]] = {
        "curiosity_gap": (
            (f"Nobody notices how {subject} works.", f"Extreme close-up reveal of {subject}"),
            (f"Watch what {subject} hides underneath.", f"Fast push-in on {subject}"),
        ),
        "contrarian": (
            (f"Everything taught about {subject} fails.", f"Split-screen myth vs reality on {subject}"),
            (f"Stop overcomplicating {subject} right now.", f"Clean minimal reset shot of {subject}"),
        ),
        "quantified_proof": (
            (f"Three numbers explain {subject} instantly.", f"Crisp metric callout card over {subject}"),
            (f"Ninety percent miss {subject} basics.", f"Bold percentage counter beside {subject}"),
        ),
        "mistake_warning": (
            (f"One tiny mistake breaks {subject}.", f"High-contrast warning highlight on {subject}"),
            (f"Never ignore {subject} under load.", f"Side-by-side failure vs clean run of {subject}"),
        ),
        "story_open": (
            (f"Yesterday {subject} changed our workflow.", f"Handheld studio desk shot introducing {subject}"),
            (f"We tested {subject} fifty times.", f"Time-lapse montage of {subject} trials"),
        ),
    }
    options = templates_by_angle[angle]
    return options[variant % len(options)]


def generate_public_hooks(
    topic: str,
    *,
    count: int = 5,
    angles: Sequence[HookAngle] | None = None,
    action: str | None = None,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
    llm_fn: Callable[[dict[str, Any]], list[dict[str, Any]] | dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    """Generate 1..10 punchy <=3.0s multi-angle hooks offline or via pluggable LLM with fallback."""
    guard_no_platform_downloader(topic, action=action)
    cleaned_topic = _clean_topic(topic)
    if not isinstance(count, int) or count < 1 or count > 10:
        raise PublicToolError("count must be an integer between 1 and 10")

    angle_cycle: list[HookAngle] = []
    if angles is not None:
        if not angles:
            raise PublicToolError("angles cannot be empty when provided")
        for ang in angles:
            if ang not in HOOK_ANGLES:
                raise PublicToolError(f"unsupported hook angle {ang!r}; choose from {', '.join(HOOK_ANGLES)}")
            angle_cycle.append(ang)
    else:
        angle_cycle = list(HOOK_ANGLES)

    _maybe_rate_limit(limiter, client_ip, "hooks")

    mode: Literal["llm", "offline_fallback"] = "offline_fallback"
    fallback_used = False
    fallback_reason: str | None = None
    hooks: list[dict[str, Any]] | None = None

    if llm_fn is not None:
        try:
            raw = llm_fn({"topic": cleaned_topic, "count": count, "angles": angle_cycle})
            guard_no_platform_downloader(raw)
            raw_items = raw.get("hooks") if isinstance(raw, Mapping) else raw
            if isinstance(raw_items, list) and len(raw_items) >= count:
                parsed_hooks: list[dict[str, Any]] = []
                for idx in range(count):
                    item = raw_items[idx]
                    if not isinstance(item, Mapping):
                        break
                    txt = " ".join(str(item.get("hook_text", "")).strip().split())
                    words = txt.split()
                    if len(words) < 3:
                        break
                    if len(words) > 8:
                        words = words[:8]
                        txt = " ".join(words)
                    wc = len(words)
                    spoken_s = round(min(3.0, max(0.6, wc / (165.0 / 60.0))), 2)
                    ang_val = item.get("angle", angle_cycle[idx % len(angle_cycle)])
                    resolved_ang = ang_val if ang_val in HOOK_ANGLES else angle_cycle[idx % len(angle_cycle)]
                    parsed_hooks.append(
                        {
                            "index": idx + 1,
                            "angle": resolved_ang,
                            "hook_text": txt,
                            "word_count": wc,
                            "char_count": len(txt),
                            "estimated_spoken_s": spoken_s,
                            "visual_suggestion": str(item.get("visual_suggestion", f"Close-up of {cleaned_topic}")),
                        }
                    )
                if len(parsed_hooks) == count:
                    hooks = parsed_hooks
                    mode = "llm"
            if hooks is None:
                fallback_used = True
                fallback_reason = "llm_returned_empty_or_incomplete_hooks"
        except ProhibitedMediaSourceError:
            raise
        except Exception as exc:
            fallback_used = True
            fallback_reason = _scrub_secrets(f"llm_error:{type(exc).__name__}")

    if hooks is None:
        digest = hashlib.sha256(f"hooks:{cleaned_topic}".encode()).digest()
        subject = _short_subject(cleaned_topic, max_words=3)
        hooks = []
        for idx in range(count):
            ang = angle_cycle[idx % len(angle_cycle)]
            variant = (idx // len(angle_cycle)) + (digest[idx % len(digest)] % 2)
            txt, vis = _offline_hook_for_angle(subject, ang, variant)
            wc = len(txt.split())
            spoken_s = round(min(3.0, max(0.6, wc / (165.0 / 60.0))), 2)
            hooks.append(
                {
                    "index": idx + 1,
                    "angle": ang,
                    "hook_text": txt,
                    "word_count": wc,
                    "char_count": len(txt),
                    "estimated_spoken_s": spoken_s,
                    "visual_suggestion": vis,
                }
            )

    return {
        "tool": "hook_generator",
        "mode": mode,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "topic": cleaned_topic,
        "count": len(hooks),
        "hooks": hooks,
    }


# ---------------------------------------------------------------------------
# Tool 3 — Multi-Platform 9:16 Safe-Zone Checker & Guide PNG Renderer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OcclusionZone:
    """Platform UI chrome region on a normalized 1080x1920 9:16 canvas."""

    zone_id: str
    label: str
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height


class OverlayBox(_ToolBaseModel):
    """Candidate caption, title, or CTA bounding box on a 9:16 frame."""

    label: str = Field(default="overlay", min_length=1, max_length=80)
    x: int = Field(ge=0, le=SAFE_ZONE_CANVAS_W)
    y: int = Field(ge=0, le=SAFE_ZONE_CANVAS_H)
    width: int = Field(gt=0, le=SAFE_ZONE_CANVAS_W)
    height: int = Field(gt=0, le=SAFE_ZONE_CANVAS_H)

    @property
    def right(self) -> int:
        return min(SAFE_ZONE_CANVAS_W, self.x + self.width)

    @property
    def bottom(self) -> int:
        return min(SAFE_ZONE_CANVAS_H, self.y + self.height)


PLATFORM_OCCLUSION_ZONES: dict[PlatformId, tuple[OcclusionZone, ...]] = {
    "tiktok": (
        OcclusionZone("tiktok_top_chrome", "TikTok Top Search & Live Bar", 0, 0, 1080, 220),
        OcclusionZone("tiktok_right_rail", "TikTok Right Engagement Rail", 900, 760, 180, 860),
        OcclusionZone("tiktok_bottom_chrome", "TikTok Bottom Handle, Caption & Audio Bar", 0, 1480, 1080, 440),
        OcclusionZone("tiktok_left_margin", "TikTok Left Safe Trim", 0, 0, 48, 1920),
    ),
    "youtube_shorts": (
        OcclusionZone("shorts_top_chrome", "YouTube Shorts Top Status & Search Bar", 0, 0, 1080, 210),
        OcclusionZone("shorts_right_rail", "YouTube Shorts Right Action Rail", 912, 840, 168, 800),
        OcclusionZone("shorts_bottom_chrome", "YouTube Shorts Bottom Channel & Title Bar", 0, 1520, 1080, 400),
        OcclusionZone("shorts_left_margin", "YouTube Shorts Left Safe Trim", 0, 0, 48, 1920),
    ),
    "instagram_reels": (
        OcclusionZone("reels_top_chrome", "Instagram Reels Top Header", 0, 0, 1080, 220),
        OcclusionZone("reels_right_rail", "Instagram Reels Right Like/Comment/Share Rail", 916, 820, 164, 820),
        OcclusionZone("reels_bottom_chrome", "Instagram Reels Bottom Handle & Audio Marquee", 0, 1500, 1080, 420),
        OcclusionZone("reels_left_margin", "Instagram Reels Left Safe Trim", 0, 0, 48, 1920),
    ),
}

PLATFORM_SAFE_RECTS: dict[PlatformId, dict[str, int]] = {
    "tiktok": {"x": 48, "y": 220, "width": 852, "height": 1260},
    "youtube_shorts": {"x": 48, "y": 210, "width": 864, "height": 1310},
    "instagram_reels": {"x": 48, "y": 220, "width": 868, "height": 1280},
}

UNIVERSAL_SAFE_RECT: dict[str, int] = {"x": 48, "y": 220, "width": 852, "height": 1260}


def _normalize_boxes(raw_boxes: Sequence[OverlayBox | Mapping[str, Any]] | None) -> list[OverlayBox]:
    if not raw_boxes:
        return []
    out: list[OverlayBox] = []
    for item in raw_boxes:
        box = item if isinstance(item, OverlayBox) else OverlayBox.model_validate(dict(item))
        guard_no_platform_downloader(box.label)
        out.append(box)
    return out


def _decode_and_normalize_frame(image_bytes: bytes) -> Image.Image:
    if not image_bytes:
        raise PublicToolError("image_bytes cannot be empty when provided")
    if len(image_bytes) > MAX_SAFE_ZONE_IMAGE_BYTES:
        raise PublicToolError(
            f"image payload exceeds maximum size of {MAX_SAFE_ZONE_IMAGE_BYTES} bytes",
            status_code=413,
        )
    try:
        with Image.open(io.BytesIO(image_bytes)) as src:
            w, h = src.size
            if w <= 0 or h <= 0 or (w * h) > MAX_SAFE_ZONE_IMAGE_PIXELS:
                raise PublicToolError("image dimensions exceed allowed safe-zone analysis limits")
            rgb = src.convert("RGB")
    except PublicToolError:
        raise
    except Exception as exc:
        raise PublicToolError(f"invalid PNG/JPEG image payload: {exc}") from exc
    if rgb.size != (SAFE_ZONE_CANVAS_W, SAFE_ZONE_CANVAS_H):
        rgb = rgb.resize((SAFE_ZONE_CANVAS_W, SAFE_ZONE_CANVAS_H), Image.Resampling.BILINEAR)
    return rgb


def _compute_saliency_edge_mask(rgb_img: Image.Image) -> np.ndarray:
    """Compute boolean high-contrast edge/stroke mask on 1080x1920 luminance array."""
    luma = np.asarray(rgb_img.convert("L"), dtype=np.float32)
    gx = np.zeros_like(luma)
    gy = np.zeros_like(luma)
    gx[:, :-1] = np.abs(luma[:, 1:] - luma[:, :-1])
    gy[:-1, :] = np.abs(luma[1:, :] - luma[:-1, :])
    grad = gx + gy
    return grad >= 36.0


def _intersection_area(ax0: int, ay0: int, ax1: int, ay1: int, bx0: int, by0: int, bx1: int, by1: int) -> int:
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0
    return (ix1 - ix0) * (iy1 - iy0)


def check_safe_zones(
    *,
    overlay_boxes: Sequence[OverlayBox | Mapping[str, Any]] | None = None,
    image_bytes: bytes | None = None,
    platforms: Sequence[PlatformId] | None = None,
    pixel_danger_threshold: float = 0.025,
    action: str | None = None,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
) -> dict[str, Any]:
    """Audit candidate 9:16 caption/overlay boxes and/or frame pixels against platform UI chrome."""
    guard_no_platform_downloader(None, action=action)
    boxes = _normalize_boxes(overlay_boxes)
    if not boxes and image_bytes is None:
        raise PublicToolError("provide at least one of overlay_boxes or image_bytes")

    selected_platforms: list[PlatformId] = list(platforms) if platforms else list(PLATFORM_OCCLUSION_ZONES)
    if not selected_platforms:
        raise PublicToolError("platforms cannot be empty")
    for plat in selected_platforms:
        if plat not in PLATFORM_OCCLUSION_ZONES:
            raise PublicToolError(f"unsupported platform {plat!r}")

    _maybe_rate_limit(limiter, client_ip, "safe_zone")

    edge_mask: np.ndarray | None = None
    if image_bytes is not None:
        norm_img = _decode_and_normalize_frame(image_bytes)
        edge_mask = _compute_saliency_edge_mask(norm_img)

    platform_reports: dict[str, Any] = {}
    all_safe = True

    for plat in selected_platforms:
        zones = PLATFORM_OCCLUSION_ZONES[plat]
        safe_rect = PLATFORM_SAFE_RECTS[plat]
        encroached: list[dict[str, Any]] = []

        # Exact pixel mask union for candidate boxes vs platform danger zones
        total_box_area = 0
        occluded_box_area = 0
        if boxes:
            danger_mask = np.zeros((SAFE_ZONE_CANVAS_H, SAFE_ZONE_CANVAS_W), dtype=bool)
            for z in zones:
                danger_mask[z.y : z.bottom, z.x : z.right] = True

            for box in boxes:
                bx0, by0, bx1, by1 = box.x, box.y, box.right, box.bottom
                b_area = max(1, (bx1 - bx0) * (by1 - by0))
                total_box_area += b_area
                occ_px = int(danger_mask[by0:by1, bx0:bx1].sum())
                occluded_box_area += occ_px

                for z in zones:
                    inter = _intersection_area(bx0, by0, bx1, by1, z.x, z.y, z.right, z.bottom)
                    if inter > 0:
                        encroached.append(
                            {
                                "zone_id": z.zone_id,
                                "zone_label": z.label,
                                "source": "overlay_box",
                                "overlay_label": box.label,
                                "overlap_ratio": round(inter / float(b_area), 4),
                            }
                        )

        occluded_ratio = round(occluded_box_area / float(total_box_area), 4) if total_box_area > 0 else 0.0

        max_zone_edge_density = 0.0
        if edge_mask is not None:
            for z in zones:
                if "left_margin" in z.zone_id:
                    continue
                patch = edge_mask[z.y : z.bottom, z.x : z.right]
                density = float(patch.mean()) if patch.size else 0.0
                max_zone_edge_density = max(max_zone_edge_density, density)
                if density >= pixel_danger_threshold:
                    encroached.append(
                        {
                            "zone_id": z.zone_id,
                            "zone_label": z.label,
                            "source": "image_pixels",
                            "edge_energy_ratio": round(density, 4),
                        }
                    )

        is_safe = len(encroached) == 0
        if not is_safe:
            all_safe = False

        safe_bottom_px = safe_rect["y"] + safe_rect["height"]
        rec_y_ratio = round((safe_bottom_px - 190) / float(SAFE_ZONE_CANVAS_H), 3)
        rec_w_ratio = round((safe_rect["width"] - 32) / float(SAFE_ZONE_CANVAS_W), 3)

        platform_reports[plat] = {
            "platform": plat,
            "safe": is_safe,
            "occluded_ratio": occluded_ratio,
            "image_danger_energy_ratio": round(max_zone_edge_density, 4),
            "encroached_zones": encroached,
            "safe_rect": safe_rect,
            "recommended_y_ratio": rec_y_ratio,
            "recommended_max_width_ratio": rec_w_ratio,
        }

    return {
        "tool": "safe_zone_checker",
        "canvas": {"width": SAFE_ZONE_CANVAS_W, "height": SAFE_ZONE_CANVAS_H, "aspect_ratio": "9:16"},
        "all_platforms_safe": all_safe,
        "universal_safe_rect": UNIVERSAL_SAFE_RECT,
        "recommended_y_ratio": 0.68,
        "recommended_max_width_ratio": 0.76,
        "platforms": platform_reports,
    }


def render_safe_zone_guide_png(
    *,
    overlay_boxes: Sequence[OverlayBox | Mapping[str, Any]] | None = None,
    image_bytes: bytes | None = None,
    platforms: Sequence[PlatformId] | None = None,
    out_path: Path | None = None,
    action: str | None = None,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
) -> bytes:
    """Render an annotated 1080x1920 9:16 PNG guide highlighting danger chrome and safe zones."""
    guard_no_platform_downloader(None, action=action)
    boxes = _normalize_boxes(overlay_boxes)
    selected_platforms: list[PlatformId] = list(platforms) if platforms else list(PLATFORM_OCCLUSION_ZONES)
    if not selected_platforms:
        raise PublicToolError("platforms cannot be empty")
    for plat in selected_platforms:
        if plat not in PLATFORM_OCCLUSION_ZONES:
            raise PublicToolError(f"unsupported platform {plat!r}")
    _maybe_rate_limit(limiter, client_ip, "safe_zone")

    if image_bytes is not None:
        base = _decode_and_normalize_frame(image_bytes).convert("RGBA")
    else:
        base = Image.new("RGBA", (SAFE_ZONE_CANVAS_W, SAFE_ZONE_CANVAS_H), (15, 23, 42, 255))

    overlay = Image.new("RGBA", (SAFE_ZONE_CANVAS_W, SAFE_ZONE_CANVAS_H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Draw union of danger zones across selected platforms
    for plat in selected_platforms:
        for z in PLATFORM_OCCLUSION_ZONES[plat]:
            odraw.rectangle(
                [z.x, z.y, z.right, z.bottom], fill=(220, 38, 38, 68), outline=(248, 113, 113, 170), width=2
            )

    # Highlight universal safe rectangle in crisp emerald green
    usr = UNIVERSAL_SAFE_RECT
    ux0, uy0 = usr["x"], usr["y"]
    ux1, uy1 = ux0 + usr["width"], uy0 + usr["height"]
    odraw.rectangle([ux0, uy0, ux1, uy1], fill=(16, 185, 129, 26), outline=(52, 211, 153, 245), width=6)

    # Draw candidate overlay boxes (red when protruding outside universal safe rect, cyan when safe)
    for box in boxes:
        inside_universal = box.x >= ux0 and box.y >= uy0 and box.right <= ux1 and box.bottom <= uy1
        fill_col = (14, 165, 233, 72) if inside_universal else (239, 68, 68, 115)
        border_col = (56, 189, 248, 255) if inside_universal else (254, 202, 202, 255)
        odraw.rectangle([box.x, box.y, box.right, box.bottom], fill=fill_col, outline=border_col, width=5)

    composited = Image.alpha_composite(base, overlay).convert("RGB")
    tdraw = ImageDraw.Draw(composited)
    if Path(render.FONT_PATH).is_file():
        title_font = ImageFont.truetype(str(render.FONT_PATH), 28)
        label_font = ImageFont.truetype(str(render.FONT_PATH), 22)
    else:
        title_font = ImageFont.load_default()
        label_font = ImageFont.load_default()

    tdraw.text((64, 38), "9:16 MULTI-PLATFORM UI DANGER CHROME (TOP)", font=title_font, fill=(254, 226, 226))
    tdraw.text(
        (ux0 + 24, uy0 + 24),
        f"UNIVERSAL SAFE ZONE ({usr['width']}x{usr['height']})",
        font=title_font,
        fill=(167, 243, 208),
    )
    tdraw.text((912, 720), "RIGHT", font=label_font, fill=(254, 202, 202))
    tdraw.text((912, 748), "RAIL", font=label_font, fill=(254, 202, 202))
    tdraw.text(
        (64, 1525),
        "BOTTOM CAPTION / HANDLE / AUDIO CHROME (AVOID TEXT HERE)",
        font=label_font,
        fill=(254, 226, 226),
    )

    buf = io.BytesIO()
    composited.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.png")
        tmp.write_bytes(png_bytes)
        os.replace(tmp, out_path)

    return png_bytes


# ---------------------------------------------------------------------------
# Tool 4 — Lossless Bidirectional SRT <-> WebVTT Subtitle Converter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubtitleCue:
    """Validated monotonic subtitle cue shared across SRT and WebVTT pipelines."""

    index: int
    start_ms: int
    end_ms: int
    text: str


_SRT_TS_RE = re.compile(r"^(\d{2,}):(\d{2}):(\d{2}),(\d{3})$")
_VTT_TS_RE = re.compile(r"^(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})$")


def _parse_ts_ms(raw_ts: str, *, fmt: SubtitleFormat) -> int:
    token = raw_ts.strip()
    if fmt == "srt":
        m = _SRT_TS_RE.match(token)
        if not m:
            raise PublicToolError(f"malformed SRT timestamp {raw_ts!r}; expected HH:MM:SS,mmm")
        hh, mm, ss, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    else:
        m = _VTT_TS_RE.match(token)
        if not m:
            raise PublicToolError(f"malformed WebVTT timestamp {raw_ts!r}; expected [HH:]MM:SS.mmm")
        hh = int(m.group(1)) if m.group(1) is not None else 0
        mm, ss, ms = int(m.group(2)), int(m.group(3)), int(m.group(4))

    if mm >= 60 or ss >= 60:
        raise PublicToolError(f"out-of-range minutes/seconds in timestamp {raw_ts!r}")
    return ((hh * 3600 + mm * 60 + ss) * 1000) + ms


def _format_ts_ms(ms_total: int, *, sep: str) -> str:
    if ms_total < 0:
        raise PublicToolError("negative timestamp is invalid")
    hh, rem = divmod(ms_total, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1_000)
    return f"{hh:02d}:{mm:02d}:{ss:02d}{sep}{ms:03d}"


def _parse_timing_line(line: str, *, fmt: SubtitleFormat) -> tuple[int, int]:
    if "-->" not in line:
        raise PublicToolError(f"missing '-->' arrow in timing line {line!r}")
    left, right = line.split("-->", 1)
    start_token = left.strip()
    right_parts = right.strip().split()
    if not start_token or not right_parts:
        raise PublicToolError(f"incomplete timing range in {line!r}")
    end_token = right_parts[0]
    if fmt == "srt" and len(right_parts) > 1:
        raise PublicToolError(f"unexpected trailing SRT tokens in timing line {line!r}")

    start_ms = _parse_ts_ms(start_token, fmt=fmt)
    end_ms = _parse_ts_ms(end_token, fmt=fmt)
    if end_ms <= start_ms:
        raise PublicToolError(f"cue end_ms ({end_ms}) must be strictly greater than start_ms ({start_ms})")
    return start_ms, end_ms


def _validate_monotonic_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    if not cues:
        raise PublicToolError("subtitle payload contains zero valid cues")
    prev_end = 0
    for cue in cues:
        if cue.start_ms < prev_end:
            raise PublicToolError(
                f"overlapping or non-monotonic cue {cue.index}: start_ms={cue.start_ms} < previous end_ms={prev_end}"
            )
        prev_end = cue.end_ms
    return cues


def parse_srt(srt_text: str) -> list[SubtitleCue]:
    """Parse and strictly validate SubRip (.srt) text into monotonic SubtitleCue objects."""
    if not isinstance(srt_text, str) or not srt_text.strip():
        raise PublicToolError("SRT subtitle payload cannot be empty")
    if len(srt_text.encode("utf-8")) > MAX_SUBTITLE_BYTES:
        raise PublicToolError(f"subtitle payload exceeds maximum size of {MAX_SUBTITLE_BYTES} bytes", status_code=413)
    guard_no_platform_downloader(srt_text)

    normalized = srt_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    blocks = re.split(r"\n\s*\n", normalized)
    cues: list[SubtitleCue] = []

    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        if "-->" in lines[0]:
            timing_line = lines[0]
            body_lines = lines[1:]
        else:
            if not lines[0].strip().isdigit() or len(lines) < 2:
                raise PublicToolError(f"malformed SRT cue header {lines[0]!r}")
            timing_line = lines[1]
            body_lines = lines[2:]

        start_ms, end_ms = _parse_timing_line(timing_line, fmt="srt")
        text = "\n".join(body_lines).strip()
        if not text:
            raise PublicToolError("SRT cue text cannot be empty")
        cues.append(SubtitleCue(index=len(cues) + 1, start_ms=start_ms, end_ms=end_ms, text=text))

    return _validate_monotonic_cues(cues)


def parse_vtt(vtt_text: str) -> list[SubtitleCue]:
    """Parse and strictly validate WebVTT (.vtt) text into monotonic SubtitleCue objects."""
    if not isinstance(vtt_text, str) or not vtt_text.strip():
        raise PublicToolError("WebVTT subtitle payload cannot be empty")
    if len(vtt_text.encode("utf-8")) > MAX_SUBTITLE_BYTES:
        raise PublicToolError(f"subtitle payload exceeds maximum size of {MAX_SUBTITLE_BYTES} bytes", status_code=413)
    guard_no_platform_downloader(vtt_text)

    normalized = vtt_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    blocks = re.split(r"\n\s*\n", normalized)
    header_block = blocks[0].split("\n")[0].strip()
    if not (header_block == "WEBVTT" or header_block.startswith("WEBVTT ") or header_block.startswith("WEBVTT\t")):
        raise PublicToolError("WebVTT payload must begin with a WEBVTT header")

    cues: list[SubtitleCue] = []
    for block in blocks[1:]:
        lines = [ln.rstrip() for ln in block.split("\n")]
        non_empty = [ln for ln in lines if ln.strip() != ""]
        if not non_empty:
            continue
        first = non_empty[0].strip()
        if first == "NOTE" or first.startswith("NOTE ") or first.startswith("NOTE\t"):
            continue
        if first in ("STYLE", "REGION") or first.startswith(("STYLE ", "REGION ")):
            continue

        if "-->" in non_empty[0]:
            timing_line = non_empty[0]
            body_lines = non_empty[1:]
        elif len(non_empty) >= 2 and "-->" in non_empty[1]:
            timing_line = non_empty[1]
            body_lines = non_empty[2:]
        else:
            raise PublicToolError(f"malformed WebVTT block starting with {first!r}")

        start_ms, end_ms = _parse_timing_line(timing_line, fmt="vtt")
        text = "\n".join(body_lines).strip()
        if not text:
            raise PublicToolError("WebVTT cue text cannot be empty")
        cues.append(SubtitleCue(index=len(cues) + 1, start_ms=start_ms, end_ms=end_ms, text=text))

    return _validate_monotonic_cues(cues)


def format_srt(cues: Sequence[SubtitleCue]) -> str:
    validated = _validate_monotonic_cues(list(cues))
    chunks: list[str] = []
    for idx, cue in enumerate(validated, start=1):
        start_s = _format_ts_ms(cue.start_ms, sep=",")
        end_s = _format_ts_ms(cue.end_ms, sep=",")
        chunks.append(f"{idx}\n{start_s} --> {end_s}\n{cue.text}")
    return "\n\n".join(chunks) + "\n"


def format_vtt(cues: Sequence[SubtitleCue]) -> str:
    validated = _validate_monotonic_cues(list(cues))
    chunks: list[str] = ["WEBVTT"]
    for idx, cue in enumerate(validated, start=1):
        start_s = _format_ts_ms(cue.start_ms, sep=".")
        end_s = _format_ts_ms(cue.end_ms, sep=".")
        chunks.append(f"{idx}\n{start_s} --> {end_s}\n{cue.text}")
    return "\n\n".join(chunks) + "\n"


def srt_to_vtt(
    srt_text: str,
    *,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
) -> str:
    """Losslessly convert validated SRT content to canonical WebVTT."""
    _maybe_rate_limit(limiter, client_ip, "subtitles")
    return format_vtt(parse_srt(srt_text))


def vtt_to_srt(
    vtt_text: str,
    *,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
) -> str:
    """Losslessly convert validated WebVTT content to canonical SubRip (.srt)."""
    _maybe_rate_limit(limiter, client_ip, "subtitles")
    return format_srt(parse_vtt(vtt_text))


def convert_subtitles(
    payload: str,
    *,
    target_format: SubtitleFormat,
    source_format: Literal["auto", "srt", "vtt"] = "auto",
    action: str | None = None,
    client_ip: str | None = None,
    limiter: PublicIpRateLimiter | None = None,
) -> dict[str, Any]:
    """Validate and convert subtitle text between SRT and WebVTT with cue timing diagnostics."""
    guard_no_platform_downloader(payload, action=action)
    if target_format not in ("srt", "vtt"):
        raise PublicToolError(f"unsupported target_format {target_format!r}; expected 'srt' or 'vtt'")
    if not isinstance(payload, str) or not payload.strip():
        raise PublicToolError("subtitle payload cannot be empty")
    if len(payload.encode("utf-8")) > MAX_SUBTITLE_BYTES:
        raise PublicToolError(f"subtitle payload exceeds maximum size of {MAX_SUBTITLE_BYTES} bytes", status_code=413)

    _maybe_rate_limit(limiter, client_ip, "subtitles")

    head = payload.lstrip("\ufeff").strip()
    if source_format == "auto":
        if head == "WEBVTT" or head.startswith(("WEBVTT ", "WEBVTT\t", "WEBVTT\n", "WEBVTT\r")):
            detected: SubtitleFormat = "vtt"
        elif re.search(r"\d{2,}:\d{2}:\d{2},\d{3}\s*-->", head):
            detected = "srt"
        else:
            detected = "srt" if target_format == "vtt" else "vtt"
    elif source_format in ("srt", "vtt"):
        detected = source_format
    else:
        raise PublicToolError(f"unsupported source_format {source_format!r}")

    cues = parse_vtt(payload) if detected == "vtt" else parse_srt(payload)
    rendered = format_vtt(cues) if target_format == "vtt" else format_srt(cues)

    return {
        "tool": "subtitle_converter",
        "source_format": detected,
        "target_format": target_format,
        "cue_count": len(cues),
        "duration_ms": cues[-1].end_ms,
        "content": rendered,
    }


# ---------------------------------------------------------------------------
# Authenticated Workspace Promotion Store (SQLite WAL + Strict 404 Isolation)
# ---------------------------------------------------------------------------


class PublicToolWorkspaceStore:
    """SQLite WAL store promoting public-tool outputs into 404-isolated tenant workspaces."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS public_tool_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    tenant_id   TEXT NOT NULL,
                    tool_kind   TEXT NOT NULL,
                    title       TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at  TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pub_tool_tenant ON public_tool_artifacts(tenant_id, created_at DESC)"
            )

    def _check_artifact_id(self, artifact_id: str) -> str:
        if not isinstance(artifact_id, str) or not _SAFE_ID_RE.match(artifact_id) or ".." in artifact_id:
            raise PublicToolNotFoundError("tool artifact not found")
        return artifact_id

    def save_tool_artifact(
        self,
        tenant_id: str,
        *,
        tool_kind: ToolKind,
        title: str,
        payload: Mapping[str, Any],
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        if tool_kind not in ("script", "hooks", "safe_zone", "subtitles"):
            raise PublicToolError(f"unsupported tool_kind {tool_kind!r}")
        clean_title = " ".join(str(title).strip().split())
        if not clean_title or len(clean_title) > 160:
            raise PublicToolError("title must be 1..160 characters")
        guard_no_platform_downloader({"title": clean_title, "payload": dict(payload)})

        aid = self._check_artifact_id(artifact_id) if artifact_id is not None else f"pta_{uuid.uuid4().hex[:16]}"
        now = _utcnow_iso()
        payload_dict = dict(payload)
        serialized = json.dumps(payload_dict, sort_keys=True)

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM public_tool_artifacts WHERE artifact_id = ?",
                (aid,),
            ).fetchone()
            if existing is not None and existing["tenant_id"] != tid:
                raise PublicToolNotFoundError("tool artifact not found")
            conn.execute(
                """
                INSERT OR REPLACE INTO public_tool_artifacts
                    (artifact_id, tenant_id, tool_kind, title, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (aid, tid, tool_kind, clean_title, serialized, now),
            )

        return {
            "artifact_id": aid,
            "tenant_id": tid,
            "tool_kind": tool_kind,
            "title": clean_title,
            "payload": payload_dict,
            "created_at": now,
        }

    def get_tool_artifact(self, tenant_id: str, artifact_id: str) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        aid = self._check_artifact_id(artifact_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT artifact_id, tenant_id, tool_kind, title, payload_json, created_at
                FROM public_tool_artifacts
                WHERE artifact_id = ? AND tenant_id = ?
                """,
                (aid, tid),
            ).fetchone()
        if row is None:
            raise PublicToolNotFoundError("tool artifact not found")
        return {
            "artifact_id": row["artifact_id"],
            "tenant_id": row["tenant_id"],
            "tool_kind": row["tool_kind"],
            "title": row["title"],
            "payload": json.loads(row["payload_json"]),
            "created_at": row["created_at"],
        }

    def list_tool_artifacts(
        self,
        tenant_id: str,
        *,
        tool_kind: ToolKind | None = None,
    ) -> list[dict[str, Any]]:
        tid = validate_tenant_id(tenant_id)
        with self._lock, self._connect() as conn:
            if tool_kind is not None:
                rows = conn.execute(
                    """
                    SELECT artifact_id, tenant_id, tool_kind, title, payload_json, created_at
                    FROM public_tool_artifacts
                    WHERE tenant_id = ? AND tool_kind = ?
                    ORDER BY created_at DESC
                    """,
                    (tid, tool_kind),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT artifact_id, tenant_id, tool_kind, title, payload_json, created_at
                    FROM public_tool_artifacts
                    WHERE tenant_id = ?
                    ORDER BY created_at DESC
                    """,
                    (tid,),
                ).fetchall()
        return [
            {
                "artifact_id": r["artifact_id"],
                "tenant_id": r["tenant_id"],
                "tool_kind": r["tool_kind"],
                "title": r["title"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_tool_artifact(self, tenant_id: str, artifact_id: str) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        aid = self._check_artifact_id(artifact_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM public_tool_artifacts WHERE artifact_id = ? AND tenant_id = ?",
                (aid, tid),
            )
            if cur.rowcount == 0:
                raise PublicToolNotFoundError("tool artifact not found")
        return {"artifact_id": aid, "deleted": True}


def public_tools_db_path(data_dir: Path | str) -> Path:
    """Canonical SQLite WAL location for tenant-promoted public-tool artifacts under `data_dir`."""
    return Path(data_dir) / "public_tools" / "workspace_artifacts.sqlite3"


def public_tools_catalog(base_url: str = "") -> dict[str, Any]:
    """Return structured public metadata, options, rate limits, and media-rights policy."""
    origin = base_url.rstrip("/")
    tools = []
    for item in PUBLIC_TOOL_PAGES:
        lim = DEFAULT_PUBLIC_TOOL_LIMITS[item["tool_kind"]]
        tools.append(
            {
                **item,
                "page_url": f"{origin}{item['page_path']}" if origin else item["page_path"],
                "api_url": f"{origin}{item['api_path']}" if origin else item["api_path"],
                "rate_limit": {
                    "capacity": lim.capacity,
                    "refill_per_s": lim.refill_per_s,
                    "scope": "per_ip",
                },
            }
        )
    return {
        "auth_required": False,
        "offline_fallback_enabled": True,
        "platform_video_downloaders_allowed": False,
        "media_rights_doc": "docs/MEDIA_RIGHTS.md",
        "templates": sorted(templates.TEMPLATES),
        "hook_angles": list(HOOK_ANGLES),
        "platforms": list(PLATFORM_OCCLUSION_ZONES),
        "subtitle_formats": ["srt", "vtt"],
        "tools": tools,
    }


def _page_shell(*, title: str, description: str, canonical: str, body_html: str) -> str:
    esc_title = html.escape(title, quote=True)
    esc_desc = html.escape(description, quote=True)
    esc_canon = html.escape(canonical, quote=True)
    ld_json = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "WebApplication",
            "name": title,
            "description": description,
            "applicationCategory": "MultimediaApplication",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
            "url": canonical,
        }
    ).replace("</", "<\\/")
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{esc_title} — Video Studio</title>\n"
        f'  <meta name="description" content="{esc_desc}">\n'
        f'  <link rel="canonical" href="{esc_canon}">\n'
        f'  <script type="application/ld+json">{ld_json}</script>\n'
        "  <style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;"
        "line-height:1.5;color:#0f172a;background:#f8fafc}"
        "header{border-bottom:1px solid #cbd5e1;padding-bottom:1rem;margin-bottom:1.5rem}"
        "nav a{margin-right:1rem;color:#0369a1;text-decoration:none;font-weight:600}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:1.25rem;margin:1rem 0}"
        "label{display:block;font-weight:600;margin-top:.75rem}"
        "input,textarea,select{width:100%;padding:.5rem;margin-top:.25rem;border:1px solid #cbd5e1;border-radius:6px}"
        "button{margin-top:1rem;background:#0f172a;color:#fff;border:0;"
        "border-radius:6px;padding:.6rem 1.2rem;cursor:pointer}"
        "pre{background:#0f172a;color:#e2e8f0;padding:1rem;border-radius:8px;overflow:auto;white-space:pre-wrap}"
        ".notice{font-size:.9rem;color:#475569;margin-top:1.5rem}"
        "</style>\n"
        "</head>\n<body>\n"
        "<header>\n"
        '  <nav aria-label="Public tools">'
        '<a href="/tools">All Free Tools</a>'
        '<a href="/tools/script-generator">Script Generator</a>'
        '<a href="/tools/hook-generator">Hook Generator</a>'
        '<a href="/tools/safe-zone-checker">9:16 Safe-Zone Checker</a>'
        '<a href="/tools/srt-vtt-converter">SRT/VTT Converter</a>'
        "</nav>\n"
        f"  <h1>{esc_title}</h1>\n"
        f"  <p>{esc_desc}</p>\n"
        "</header>\n"
        f"<main>{body_html}</main>\n"
        '<footer class="notice">'
        "No login required. Rate-limited per IP. Uses offline fallback when no LLM key is configured. "
        "Third-party platform video downloaders, rippers, and scrapers are strictly prohibited "
        "(see docs/MEDIA_RIGHTS.md)."
        "</footer>\n"
        "</body>\n</html>\n"
    )


def render_public_tool_page(tool_slug: str | None = None, *, base_url: str = "") -> str:
    """Render an SEO-ready zero-login public HTML page for `/tools` or `/tools/{tool_slug}`."""
    origin = base_url.rstrip("/")
    if tool_slug is None:
        cards = []
        for item in PUBLIC_TOOL_PAGES:
            cards.append(
                '<section class="card">'
                f'<h2><a href="{html.escape(item["page_path"], quote=True)}">'
                f"{html.escape(item['title'])}</a></h2>"
                f"<p>{html.escape(item['description'])}</p>"
                f"<p>API: <code>{html.escape(item['method'])} {html.escape(item['api_path'])}</code></p>"
                "</section>"
            )
        return _page_shell(
            title="Free Video Creator Tools",
            description=(
                "Zero-login creator tools for short-form video scripts, viral hooks, "
                "9:16 safe zones, and lossless SRT/WebVTT subtitle conversion."
            ),
            canonical=f"{origin}/tools" if origin else "/tools",
            body_html="\n".join(cards),
        )

    cleaned_slug = tool_slug.strip().lower()
    if _PROHIBITED_SLUG_RE.search(cleaned_slug):
        raise ProhibitedMediaSourceError(
            f"Prohibited tool {cleaned_slug!r}: third-party platform video downloaders and rippers "
            "are forbidden per docs/MEDIA_RIGHTS.md."
        )
    guard_no_platform_downloader(cleaned_slug, action=cleaned_slug)
    meta = _PUBLIC_TOOL_BY_SLUG.get(cleaned_slug)
    if meta is None:
        raise PublicToolNotFoundError(f"public tool page {tool_slug!r} not found")

    if cleaned_slug == "script-generator":
        body_html = (
            '<section class="card"><form id="tool-form">'
            '<label for="topic">Video topic</label>'
            '<input id="topic" name="topic" required minlength="3" maxlength="300" '
            'placeholder="How deep-sea hydrothermal vents work">'
            '<label for="duration">Target duration (seconds, 15-180)</label>'
            '<input id="duration" name="target_duration_s" type="number" min="15" max="180" value="45">'
            '<label for="tone">Tone</label>'
            '<select id="tone" name="tone"><option value="bold">bold</option>'
            '<option value="cinematic">cinematic</option>'
            '<option value="minimal">minimal</option><option value="calm">calm</option></select>'
            '<button type="submit">Generate Script</button></form>'
            '<pre id="output">Submit a topic to generate a structured script.</pre></section>'
            "<script>"
            "document.getElementById('tool-form').addEventListener('submit',async(e)=>{e.preventDefault();"
            "const r=await fetch('/v1/public-tools/script',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({topic:topic.value,target_duration_s:Number(duration.value),tone:tone.value})});"
            "output.textContent=JSON.stringify(await r.json(),null,2);});"
            "</script>"
        )
    elif cleaned_slug == "hook-generator":
        body_html = (
            '<section class="card"><form id="tool-form">'
            '<label for="topic">Video topic</label>'
            '<input id="topic" name="topic" required minlength="3" maxlength="300" '
            'placeholder="Repeatable 9:16 vertical video workflows">'
            '<label for="count">Number of hooks (1-10)</label>'
            '<input id="count" name="count" type="number" min="1" max="10" value="5">'
            '<button type="submit">Generate Hooks</button></form>'
            '<pre id="output">Submit a topic to generate multi-angle 3-second hooks.</pre></section>'
            "<script>"
            "document.getElementById('tool-form').addEventListener('submit',async(e)=>{e.preventDefault();"
            "const r=await fetch('/v1/public-tools/hooks',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({topic:topic.value,count:Number(count.value)})});"
            "output.textContent=JSON.stringify(await r.json(),null,2);});"
            "</script>"
        )
    elif cleaned_slug == "safe-zone-checker":
        body_html = (
            '<section class="card"><form id="tool-form">'
            '<label for="boxes">Overlay boxes JSON (1080x1920 coordinates)</label>'
            '<textarea id="boxes" rows="4">[{"label":"caption","x":96,"y":980,"width":760,"height":180}]</textarea>'
            '<button type="submit">Check Safe Zones</button></form>'
            '<pre id="output">Check overlays against TikTok, Shorts, and Reels chrome.</pre></section>'
            "<script>"
            "document.getElementById('tool-form').addEventListener('submit',async(e)=>{e.preventDefault();"
            "const r=await fetch('/v1/public-tools/safe-zone/check',"
            "{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({overlay_boxes:JSON.parse(boxes.value)})});"
            "output.textContent=JSON.stringify(await r.json(),null,2);});"
            "</script>"
        )
    else:
        body_html = (
            '<section class="card"><form id="tool-form">'
            '<label for="payload">SRT or WebVTT subtitles</label>'
            '<textarea id="payload" rows="6" '
            'placeholder="1&#10;00:00:00,250 --&gt; 00:00:02,600&#10;Hello world"></textarea>'
            '<label for="target">Target format</label>'
            '<select id="target" name="target_format"><option value="vtt">WebVTT (.vtt)</option>'
            '<option value="srt">SubRip (.srt)</option></select>'
            '<button type="submit">Convert Subtitles</button></form>'
            '<pre id="output">Paste SRT or WebVTT to validate and convert losslessly.</pre></section>'
            "<script>"
            "document.getElementById('tool-form').addEventListener('submit',async(e)=>{e.preventDefault();"
            "const r=await fetch('/v1/public-tools/subtitles/convert',"
            "{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({payload:payload.value,target_format:target.value})});"
            "output.textContent=JSON.stringify(await r.json(),null,2);});"
            "</script>"
        )

    canonical = f"{origin}{meta['page_path']}" if origin else meta["page_path"]
    return _page_shell(
        title=meta["title"],
        description=meta["description"],
        canonical=canonical,
        body_html=body_html,
    )


__all__ = [
    "DEFAULT_PUBLIC_TOOL_LIMITS",
    "HOOK_ANGLES",
    "HookAngle",
    "Limit",
    "MAX_SAFE_ZONE_IMAGE_BYTES",
    "MAX_SAFE_ZONE_IMAGE_PIXELS",
    "MAX_SUBTITLE_BYTES",
    "OcclusionZone",
    "OverlayBox",
    "PLATFORM_OCCLUSION_ZONES",
    "PLATFORM_SAFE_RECTS",
    "PROHIBITED_MEDIA_DOMAINS",
    "PUBLIC_TOOL_PAGES",
    "PlatformId",
    "ProhibitedMediaSourceError",
    "PublicIpRateLimiter",
    "PublicToolError",
    "PublicToolNotFoundError",
    "PublicToolRateLimitError",
    "PublicToolSlug",
    "PublicToolWorkspaceStore",
    "SAFE_ZONE_CANVAS_H",
    "SAFE_ZONE_CANVAS_W",
    "SubtitleCue",
    "SubtitleFormat",
    "ToolKind",
    "UNIVERSAL_SAFE_RECT",
    "Verdict",
    "check_safe_zones",
    "convert_subtitles",
    "format_srt",
    "format_vtt",
    "generate_public_hooks",
    "generate_public_script",
    "guard_no_platform_downloader",
    "normalize_client_ip_bucket",
    "parse_srt",
    "parse_vtt",
    "public_tools_catalog",
    "public_tools_db_path",
    "render_public_tool_page",
    "render_safe_zone_guide_png",
    "srt_to_vtt",
    "validate_tenant_id",
    "vtt_to_srt",
]
