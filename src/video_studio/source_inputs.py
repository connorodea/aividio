"""Multimodal source ingest (URL, PDF, social post, audio upload) -> summarized script, matched visuals, and MP4."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
import wave
import zlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, runtime_checkable
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, BeforeValidator, Field, TypeAdapter
from sqlalchemy.orm import Session

from video_studio import align as align_mod
from video_studio import captions as captions_mod
from video_studio import ingest, storage
from video_studio import render as render_mod
from video_studio.align import Word
from video_studio.db import Job, Upload, UploadStatus
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionFont,
    CaptionPreset,
    CaptionStyle,
    CaptionWord,
    Card,
    CutFx,
    Item,
    Provenance,
    Timeline,
    VisualClip,
)

InputKind = Literal["url", "pdf", "social_post", "audio"]
VisualMotif = Literal["finance", "tech", "science", "security", "launch", "network", "editorial"]

_SAFE_ENV_KEYS = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_DEFAULT_SAFE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_SKIP_HTML_TAGS = frozenset(
    {"script", "style", "noscript", "nav", "footer", "header", "aside", "svg", "form", "button", "iframe"}
)
_BLOCK_HTML_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "li", "blockquote", "article", "section"})
_PDF_FORBIDDEN_TOKENS_RE = re.compile(rb"/(?:JS|JavaScript|Launch|EmbeddedFile|RichMedia|Encrypt)\b")
_PDF_PAGE_TOKEN_RE = re.compile(rb"/Type\s*/Page\b")

_MOTIF_KEYWORDS: tuple[tuple[VisualMotif, tuple[str, ...]], ...] = (
    (
        "finance",
        (
            "revenue",
            "growth",
            "profit",
            "margin",
            "margins",
            "market",
            "budget",
            "cost",
            "costs",
            "price",
            "chart",
            "charts",
            "quarter",
            "quarterly",
            "sales",
            "roi",
        ),
    ),
    (
        "tech",
        (
            "code",
            "ai",
            "model",
            "models",
            "system",
            "systems",
            "server",
            "servers",
            "latency",
            "cloud",
            "api",
            "agent",
            "agents",
            "pipeline",
            "pipelines",
            "software",
            "gpu",
            "compute",
            "quantized",
        ),
    ),
    (
        "security",
        (
            "security",
            "risk",
            "warning",
            "guard",
            "shield",
            "audit",
            "audits",
            "threat",
            "safe",
            "isolation",
            "isolated",
            "privacy",
            "lock",
        ),
    ),
    (
        "launch",
        (
            "launch",
            "launched",
            "launching",
            "rocket",
            "ship",
            "shipping",
            "milestone",
            "milestones",
            "release",
            "velocity",
            "goal",
            "scale",
            "rollout",
        ),
    ),
    (
        "science",
        (
            "science",
            "data",
            "study",
            "research",
            "experiment",
            "metric",
            "metrics",
            "sample",
            "energy",
            "signal",
            "throughput",
        ),
    ),
    (
        "network",
        (
            "global",
            "globally",
            "network",
            "world",
            "team",
            "teams",
            "community",
            "social",
            "thread",
            "share",
            "audience",
            "connect",
        ),
    ),
)

_MOTIF_PALETTES: dict[VisualMotif, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "finance": ((12, 38, 34), (6, 22, 28), (16, 185, 129)),
    "tech": ((18, 28, 62), (10, 16, 38), (56, 189, 248)),
    "science": ((32, 22, 58), (16, 12, 34), (168, 85, 247)),
    "security": ((46, 22, 28), (24, 12, 18), (245, 158, 11)),
    "launch": ((44, 24, 52), (18, 14, 34), (249, 115, 22)),
    "network": ((14, 36, 54), (10, 20, 34), (6, 182, 212)),
    "editorial": ((24, 32, 48), (14, 18, 30), (148, 163, 184)),
}


class SourceInputError(RuntimeError):
    """Raised on media conversion, transcription, or rendering failures."""


class SourceInputValidationError(ValueError):
    """Raised when an input URL, PDF, social post, or audio file violates validation or security rules."""


class SourceInputNotFoundError(LookupError):
    """Raised with strict HTTP 404 semantics on cross-tenant access, missing resources, or path escapes."""

    status_code: int = 404

    def __init__(self, message: str = "source input resource not found") -> None:
        super().__init__(message)
        self.status_code = 404


class ArticleUrlSource(BaseModel):
    kind: Literal["url"] = "url"
    url: str = Field(min_length=8, max_length=2048)


class PdfUploadSource(BaseModel):
    kind: Literal["pdf"] = "pdf"
    upload_id: str = Field(min_length=1, max_length=128)


class SocialPostSource(BaseModel):
    kind: Literal["social_post"] = "social_post"
    text: str = Field(min_length=1, max_length=25000)
    author_handle: str | None = Field(default=None, max_length=80)
    platform: str | None = Field(default=None, max_length=40)


class AudioUploadSource(BaseModel):
    kind: Literal["audio"] = "audio"
    upload_id: str = Field(min_length=1, max_length=128)
    language: str | None = Field(default=None, min_length=2, max_length=16)


def normalize_source_input(raw: object) -> object:
    """Accept canonical `{kind, ...}` payloads plus shorthand (`{url}`, `{pdf_upload_id}`, `{audio_upload_id}`)."""
    if not isinstance(raw, Mapping):
        return raw
    data = dict(raw)
    if "kind" in data and data["kind"] is not None:
        kind = data["kind"]
        if kind == "pdf" and "upload_id" not in data and "pdf_upload_id" in data:
            data["upload_id"] = str(data.pop("pdf_upload_id"))
        elif kind == "audio" and "upload_id" not in data and "audio_upload_id" in data:
            data["upload_id"] = str(data.pop("audio_upload_id"))
        if "upload_id" in data and data["upload_id"] is not None:
            data["upload_id"] = str(data["upload_id"])
        return data

    matches: list[str] = []
    if "url" in data:
        matches.append("url")
    if "pdf_upload_id" in data:
        matches.append("pdf")
    if "audio_upload_id" in data:
        matches.append("audio")
    if "text" in data:
        matches.append("social_post")
    if len(matches) != 1:
        raise ValueError(
            "source must specify kind ('url', 'pdf', 'social_post', or 'audio') or exactly one of "
            "url, pdf_upload_id, audio_upload_id, or text"
        )
    inferred = matches[0]
    data["kind"] = inferred
    if inferred == "pdf":
        data["upload_id"] = str(data.pop("pdf_upload_id"))
    elif inferred == "audio":
        data["upload_id"] = str(data.pop("audio_upload_id"))
    return data


SourceInputSpec = Annotated[
    ArticleUrlSource | PdfUploadSource | SocialPostSource | AudioUploadSource,
    Field(discriminator="kind"),
]
SourceInput = Annotated[SourceInputSpec, BeforeValidator(normalize_source_input)]
_SOURCE_INPUT_ADAPTER: TypeAdapter[SourceInputSpec] = TypeAdapter(SourceInput)


def parse_source_input(raw: object) -> SourceInputSpec:
    """Validate a serialized dict or shorthand mapping into a concrete `SourceInputSpec`."""
    return _SOURCE_INPUT_ADAPTER.validate_python(raw)


def source_default_topic(spec: SourceInputSpec, *, upload_filename: str | None = None) -> str:
    """Derive a clean non-empty job topic when `POST /v1/jobs` receives `source` without an explicit `topic`."""
    if isinstance(spec, ArticleUrlSource):
        parts = urlsplit(spec.url.strip())
        host = parts.hostname or "article"
        path = parts.path.strip("/")
        label = f"{host}/{path}" if path else host
        candidate = f"Article: {label}"
    elif isinstance(spec, PdfUploadSource):
        name = (upload_filename or f"pdf-{spec.upload_id[:8]}").strip()
        candidate = f"PDF: {name}"
    elif isinstance(spec, AudioUploadSource):
        name = (upload_filename or f"audio-{spec.upload_id[:8]}").strip()
        candidate = f"Audio: {name}"
    else:
        preview = " ".join(spec.text.split())[:80].strip()
        candidate = preview or "Social post video"
    cleaned = " ".join(candidate.split())[:200].strip()
    return cleaned if len(cleaned) >= 3 else "Source video"


class SourceScene(BaseModel):
    scene_index: int = Field(ge=0)
    narration: str = Field(min_length=1, max_length=400)
    caption_text: str = Field(min_length=1, max_length=200)
    callout_heading: str = Field(default="", max_length=80)
    motif: VisualMotif = "editorial"
    matched_keywords: list[str] = Field(default_factory=list)
    start_ms: int | None = None
    duration_ms: int | None = None
    words: list[CaptionWord] | None = None


class SourceScriptPlan(BaseModel):
    input_kind: InputKind
    title: str = Field(min_length=1, max_length=200)
    hook: str = Field(min_length=1, max_length=200)
    scenes: list[SourceScene] = Field(min_length=1, max_length=40)
    provenance: Provenance
    audio_source_path: Path | None = Field(default=None, exclude=True)
    audio_duration_ms: int | None = None


@runtime_checkable
class AudioTranscriber(Protocol):
    """Pluggable word-level speech transcriber."""

    def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]: ...


@runtime_checkable
class NarrationSynthesizer(Protocol):
    """Pluggable scene narration WAV generator returning `duration_ms`."""

    def synthesize_scene_narration(self, text: str, *, scene_index: int, out_path: Path) -> int: ...


@dataclass(frozen=True)
class SourceVideoRenderResult:
    input_kind: InputKind
    plan: SourceScriptPlan
    timeline: Timeline
    job_dir: Path
    output_mp4: Path
    verify_summary: dict[str, Any]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k in _SAFE_ENV_KEYS if (v := os.environ.get(k))}
    env.setdefault("PATH", _DEFAULT_SAFE_PATH)
    return env


@contextmanager
def _atomic_sibling_path(dst_path: Path) -> Iterator[Path]:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst.suffix or ".tmp"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.stem}.", suffix=suffix, dir=str(dst.parent))
    os.close(fd)
    tmp = Path(raw_tmp)
    try:
        yield tmp
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _hardlink_or_exdev_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(src, dst)


def match_visual_motif(text: str) -> tuple[VisualMotif, list[str]]:
    """Deterministically map spoken text to a semantic visual motif and matched keywords."""
    tokens = [re.sub(r"[^a-z0-9]", "", w.lower()) for w in text.split()]
    token_set = {t for t in tokens if t}

    best_motif: VisualMotif = "editorial"
    best_hits: list[str] = []
    for motif, kw_list in _MOTIF_KEYWORDS:
        hits = [kw for kw in kw_list if kw in token_set]
        if len(hits) > len(best_hits):
            best_motif = motif
            best_hits = hits
    return best_motif, best_hits[:4]


def _clean_caption_text(text: str, *, limit: int = 180) -> str:
    collapsed = " ".join(text.split()).strip()
    if len(collapsed) <= limit:
        return collapsed or "Key takeaway"
    cut = collapsed[: limit - 1].rsplit(" ", 1)[0].strip()
    return (cut or collapsed[: limit - 1]).rstrip(",;:") + "."


def _split_prose_into_sentences(text: str) -> list[str]:
    normalized = re.sub(r"\s+", " ", text).strip()
    if not normalized:
        return []
    raw_parts = re.split(r"(?<=[.!?])\s+", normalized)
    out: list[str] = []
    for part in raw_parts:
        cleaned = part.strip(" -\t\r\n")
        if len(cleaned) >= 8:
            out.append(cleaned)
    if not out and len(normalized) >= 4:
        out.append(normalized)
    return out


def _select_summarized_sentences(sentences: list[str], *, max_scenes: int) -> list[str]:
    if not sentences:
        return []
    if len(sentences) <= max_scenes:
        return sentences[:max_scenes]

    stop_words = {
        "the",
        "and",
        "for",
        "that",
        "with",
        "this",
        "from",
        "into",
        "were",
        "have",
        "has",
        "are",
        "was",
        "will",
        "their",
        "across",
        "using",
    }
    freq: dict[str, int] = {}
    for sent in sentences:
        for tok in re.findall(r"[a-zA-Z]{4,}", sent.lower()):
            if tok not in stop_words:
                freq[tok] = freq.get(tok, 0) + 1

    scored: list[tuple[float, int]] = []
    for idx, sent in enumerate(sentences):
        words = re.findall(r"[a-zA-Z]{4,}", sent.lower())
        tf_score = sum(freq.get(w, 0) for w in set(words)) / max(1.0, math.sqrt(len(words) + 2))
        lead_bonus = 2.5 if idx == 0 else (1.0 if idx == 1 else 0.0)
        scored.append((tf_score + lead_bonus, idx))

    chosen_indices = sorted(idx for _, idx in sorted(scored, reverse=True)[:max_scenes])
    return [sentences[i] for i in chosen_indices]


def _build_scenes_from_sentences(sentences: list[str], *, max_scenes: int) -> list[SourceScene]:
    picked = _select_summarized_sentences(sentences, max_scenes=max(1, max_scenes))
    scenes: list[SourceScene] = []
    for idx, sent in enumerate(picked):
        narration = _clean_caption_text(sent, limit=320)
        caption = _clean_caption_text(narration, limit=180)
        motif, hits = match_visual_motif(narration)
        heading = (hits[0].upper() if hits else motif.upper())[:40]
        scenes.append(
            SourceScene(
                scene_index=idx,
                narration=narration,
                caption_text=caption,
                callout_heading=heading,
                motif=motif,
                matched_keywords=hits,
            )
        )
    return scenes


class _ArticleHTMLParser(HTMLParser):
    """Stdlib HTML parser stripping scripts/styles/nav/footer and extracting article blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_h1 = False
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self._cur_block: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
            self._flush_block()
        elif t in _BLOCK_HTML_TAGS or t == "br":
            self._flush_block()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
            self._flush_block()
        elif t in _BLOCK_HTML_TAGS:
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._in_h1:
            self.h1_parts.append(data)
        self._cur_block.append(data)

    def _flush_block(self) -> None:
        if not self._cur_block:
            return
        joined = " ".join("".join(self._cur_block).split()).strip()
        self._cur_block.clear()
        if len(joined) >= 12:
            self.blocks.append(joined)

    def finalize(self) -> None:
        self._flush_block()


def _validate_url_with_netguard(url: str) -> None:
    try:
        netguard.require_public_https(url)
        parts = urlsplit(url)
        if not parts.hostname:
            raise SourceInputValidationError("URL is missing hostname")
        netguard.public_addresses(parts.hostname, parts.port or 443)
    except ProviderError as exc:
        raise SourceInputValidationError(f"blocked article URL: {exc}") from exc


def validate_article_url(url: str) -> str:
    """Validate an article URL through `providers/netguard.py` before queueing or fetching."""
    cleaned = url.strip()
    _validate_url_with_netguard(cleaned)
    return cleaned


def extract_article_source(
    url: str,
    *,
    transport: httpx.BaseTransport | None = None,
    max_bytes: int = 2 * 1024 * 1024,
    max_redirects: int = 5,
    timeout_s: float = 15.0,
    max_scenes: int = 5,
) -> SourceScriptPlan:
    """Fetch an HTTPS article through `netguard` (checking every redirect hop) and summarize into scenes."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    current_url = url.strip()
    visited: set[str] = set()
    body_bytes = bytearray()

    with httpx.Client(transport=transport, follow_redirects=False, timeout=timeout_s) as client:
        for hop in range(max_redirects + 1):
            if current_url in visited:
                raise SourceInputValidationError("redirect loop detected")
            visited.add(current_url)
            _validate_url_with_netguard(current_url)

            try:
                with client.stream(
                    "GET",
                    current_url,
                    headers={
                        "User-Agent": "VideoStudioIngest/1.0",
                        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
                    },
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        if hop >= max_redirects:
                            raise SourceInputValidationError(f"exceeded max_redirects ({max_redirects})")
                        loc = resp.headers.get("Location", "").strip()
                        if not loc:
                            raise SourceInputValidationError("redirect response missing Location header")
                        current_url = urljoin(current_url, loc)
                        continue

                    if not 200 <= resp.status_code < 300:
                        raise SourceInputValidationError(f"article URL returned HTTP {resp.status_code}")

                    ctype = resp.headers.get("Content-Type", "text/html").split(";", 1)[0].strip().lower()
                    if ctype and ctype not in ("text/html", "application/xhtml+xml", "text/plain"):
                        raise SourceInputValidationError(f"unsupported article Content-Type: {ctype!r}")

                    clen = resp.headers.get("Content-Length")
                    if clen and clen.isdigit() and int(clen) > max_bytes:
                        raise SourceInputValidationError(f"article exceeds max_bytes ({max_bytes})")

                    body_bytes.clear()
                    for chunk in resp.iter_bytes():
                        body_bytes.extend(chunk)
                        if len(body_bytes) > max_bytes:
                            raise SourceInputValidationError(f"article stream exceeded max_bytes ({max_bytes})")
                    break
            except httpx.HTTPError as exc:
                raise SourceInputValidationError(f"failed fetching article URL: {exc}") from exc
        else:
            raise SourceInputValidationError(f"exceeded max_redirects ({max_redirects})")

    html_text = body_bytes.decode("utf-8", errors="replace")
    parser = _ArticleHTMLParser()
    parser.feed(html_text)
    parser.finalize()

    raw_title = " ".join("".join(parser.h1_parts or parser.title_parts).split()).strip()
    sentences: list[str] = []
    for blk in parser.blocks:
        if raw_title and blk == raw_title:
            continue
        sentences.extend(_split_prose_into_sentences(blk))

    if not sentences:
        sentences = _split_prose_into_sentences(re.sub(r"<[^>]+>", " ", html_text))
    if not sentences:
        raise SourceInputValidationError("article contained no extractable prose")

    scenes = _build_scenes_from_sentences(sentences, max_scenes=max_scenes)
    title = _clean_caption_text(raw_title or scenes[0].narration, limit=140)
    hook = _clean_caption_text(scenes[0].narration, limit=160)
    return SourceScriptPlan(
        input_kind="url",
        title=title,
        hook=hook,
        scenes=scenes,
        provenance=Provenance(
            source="article_url",
            url=current_url,
            license="user-supplied-url",
        ),
    )


def _decode_pdf_literal(data: bytes, start: int) -> tuple[str, int]:
    """Decode a PDF literal string `(...)` starting right after the opening `(`."""
    out = bytearray()
    depth = 1
    i = start
    n = len(data)
    while i < n and depth > 0:
        b = data[i]
        if b == 0x5C:  # backslash escape
            i += 1
            if i >= n:
                break
            esc = data[i]
            if esc in b"01234567":
                oct_digits = bytes([esc])
                for _ in range(2):
                    if i + 1 < n and data[i + 1] in b"01234567":
                        i += 1
                        oct_digits += bytes([data[i]])
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            elif esc == ord("n"):
                out.append(0x0A)
            elif esc == ord("r"):
                out.append(0x0D)
            elif esc == ord("t"):
                out.append(0x09)
            elif esc == ord("b"):
                out.append(0x08)
            elif esc == ord("f"):
                out.append(0x0C)
            elif esc in (0x0A, 0x0D):
                if esc == 0x0D and i + 1 < n and data[i + 1] == 0x0A:
                    i += 1
            else:
                out.append(esc)
        elif b == ord("("):
            depth += 1
            out.append(b)
        elif b == ord(")"):
            depth -= 1
            if depth > 0:
                out.append(b)
        else:
            out.append(b)
        i += 1

    raw = bytes(out)
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace"), i
    return raw.decode("latin-1", errors="replace"), i


def _decode_pdf_hex_string(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"\s+", b"", hex_bytes)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        raw = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _parse_pdf_content_stream_text(stream_bytes: bytes) -> str:
    """Extract readable text from a PDF content stream (`Tj`, `TJ`, `'`, `\"`, `<FEFF...>`)."""
    pieces: list[str] = []
    pending_str: str | None = None
    pending_array: list[str] | None = None

    i = 0
    n = len(stream_bytes)
    while i < n:
        ch = stream_bytes[i]
        if ch in b" \t\r\n\x0c\x00":
            i += 1
            continue
        if ch == ord("%"):
            while i < n and stream_bytes[i] not in b"\r\n":
                i += 1
            continue
        if ch == ord("("):
            s_val, i = _decode_pdf_literal(stream_bytes, i + 1)
            if pending_array is not None:
                pending_array.append(s_val)
            else:
                pending_str = s_val
            continue
        if ch == ord("<") and (i + 1 >= n or stream_bytes[i + 1] != ord("<")):
            end_hex = stream_bytes.find(b">", i + 1)
            if end_hex == -1:
                break
            h_val = _decode_pdf_hex_string(stream_bytes[i + 1 : end_hex])
            i = end_hex + 1
            if pending_array is not None:
                pending_array.append(h_val)
            else:
                pending_str = h_val
            continue
        if ch == ord("["):
            pending_array = []
            i += 1
            continue
        if ch == ord("]"):
            i += 1
            # Peek next operator (`TJ`)
            while i < n and stream_bytes[i] in b" \t\r\n":
                i += 1
            if stream_bytes[i : i + 2] == b"TJ":
                if pending_array:
                    pieces.append("".join(pending_array))
                i += 2
            pending_array = None
            continue

        # Number or operator token
        j = i
        while j < n and stream_bytes[j] not in b" \t\r\n\x0c\x00()<>[]/%":
            j += 1
        if j == i:
            i += 1
            continue
        tok = stream_bytes[i:j]
        i = j

        if pending_array is not None:
            try:
                kern = float(tok.decode("ascii"))
                if kern < -100.0 and (not pending_array or not pending_array[-1].endswith(" ")):
                    pending_array.append(" ")
            except ValueError:
                pass
            continue

        if tok in (b"Tj", b"'", b'"'):
            if tok in (b"'", b'"'):
                pieces.append("\n")
            if pending_str:
                pieces.append(pending_str)
            pending_str = None
        elif tok in (b"Td", b"TD", b"T*", b"ET"):
            pieces.append("\n")

    return "".join(pieces)


def _extract_pdf_lines(
    pdf_path: Path,
    *,
    max_pdf_bytes: int = 25 * 1024 * 1024,
    max_pages: int = 50,
    max_decompressed_stream_bytes: int = 4 * 1024 * 1024,
    max_total_decompressed_bytes: int = 16 * 1024 * 1024,
) -> tuple[list[str], int]:
    """Validate PDF header, active-content/encryption rules, page & zip-bomb caps, returning `(lines, page_count)`."""
    path = Path(pdf_path)
    if not path.is_file():
        raise SourceInputValidationError("PDF file does not exist")
    file_size = path.stat().st_size
    if file_size > max_pdf_bytes:
        raise SourceInputValidationError(f"PDF exceeds max_pdf_bytes ({max_pdf_bytes})")

    raw = path.read_bytes()
    if not raw.startswith(b"%PDF-"):
        raise SourceInputValidationError("file does not have a valid %PDF- header")

    # Strip binary stream payloads before scanning PDF object dictionaries
    stream_spans: list[tuple[int, int, bytes, bytes]] = []
    non_stream_parts: list[bytes] = []
    cursor = 0
    for m in re.finditer(rb"(<<.*?>>)\s*stream(?:\r\n|\n)", raw, flags=re.DOTALL):
        dict_bytes = m.group(1)
        data_start = m.end()
        end_pos = raw.find(b"endstream", data_start)
        if end_pos == -1:
            raise SourceInputValidationError("malformed PDF stream without endstream")
        non_stream_parts.append(raw[cursor : m.start(0)] + dict_bytes)
        payload = raw[data_start:end_pos]
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith(b"\n") or payload.endswith(b"\r"):
            payload = payload[:-1]
        stream_spans.append((data_start, end_pos, dict_bytes, payload))
        cursor = end_pos + len(b"endstream")
    non_stream_parts.append(raw[cursor:])
    dict_only_bytes = b"\n".join(non_stream_parts)

    if _PDF_FORBIDDEN_TOKENS_RE.search(dict_only_bytes):
        raise SourceInputValidationError("refusing PDF with active content or encryption")

    page_count = len(_PDF_PAGE_TOKEN_RE.findall(dict_only_bytes))
    if page_count > max_pages:
        raise SourceInputValidationError(f"PDF page count {page_count} exceeds max_pages ({max_pages})")

    total_decompressed = 0
    extracted_chunks: list[str] = []
    for _, _, dict_bytes, payload in stream_spans:
        if b"/Subtype" in dict_bytes and b"/Image" in dict_bytes:
            continue
        if b"/FlateDecode" in dict_bytes:
            decomp = zlib.decompressobj()
            try:
                decoded = decomp.decompress(payload, max_decompressed_stream_bytes + 1)
                if decomp.unconsumed_tail or len(decoded) > max_decompressed_stream_bytes:
                    raise SourceInputValidationError("PDF FlateDecode stream exceeds decompressed byte limit")
                tail = decomp.flush()
                decoded += tail
                if len(decoded) > max_decompressed_stream_bytes:
                    raise SourceInputValidationError("PDF FlateDecode stream exceeds decompressed byte limit")
            except zlib.error as exc:
                raise SourceInputValidationError(f"corrupt PDF FlateDecode stream: {exc}") from exc
        else:
            if len(payload) > max_decompressed_stream_bytes:
                raise SourceInputValidationError("uncompressed PDF stream exceeds limit")
            decoded = payload

        total_decompressed += len(decoded)
        if total_decompressed > max_total_decompressed_bytes:
            raise SourceInputValidationError("PDF total decompressed stream bytes exceeded limit")

        if b"Tj" in decoded or b"TJ" in decoded or b"'" in decoded or b'"' in decoded:
            txt = _parse_pdf_content_stream_text(decoded)
            if txt.strip():
                extracted_chunks.append(txt)

    full_text = "\n".join(extracted_chunks)
    lines = [" ".join(ln.split()).strip() for ln in full_text.splitlines() if " ".join(ln.split()).strip()]
    if not lines:
        raise SourceInputValidationError("PDF contains no extractable text")
    return lines, page_count


def validate_pdf_upload(
    pdf_path: Path,
    *,
    max_pdf_bytes: int = 25 * 1024 * 1024,
    max_pages: int = 50,
) -> int:
    """Validate an uploaded PDF file at `POST /v1/uploads/{id}/complete`, returning page count."""
    _, page_count = _extract_pdf_lines(pdf_path, max_pdf_bytes=max_pdf_bytes, max_pages=max_pages)
    return page_count


def extract_pdf_source(
    pdf_path: Path,
    *,
    upload_id: str | None = None,
    max_pdf_bytes: int = 25 * 1024 * 1024,
    max_pages: int = 50,
    max_decompressed_stream_bytes: int = 4 * 1024 * 1024,
    max_total_decompressed_bytes: int = 16 * 1024 * 1024,
    max_scenes: int = 5,
) -> SourceScriptPlan:
    """Validate and extract prose from a PDF 1.x file with active-content and zip-bomb guards."""
    lines, _ = _extract_pdf_lines(
        pdf_path,
        max_pdf_bytes=max_pdf_bytes,
        max_pages=max_pages,
        max_decompressed_stream_bytes=max_decompressed_stream_bytes,
        max_total_decompressed_bytes=max_total_decompressed_bytes,
    )

    heading_candidate = lines[0] if len(lines) > 1 and not lines[0].endswith(".") else ""
    body_text = " ".join(lines[1:] if heading_candidate else lines)
    sentences = _split_prose_into_sentences(body_text or lines[0])
    if not sentences:
        raise SourceInputValidationError("PDF contains no usable sentences")

    scenes = _build_scenes_from_sentences(sentences, max_scenes=max_scenes)
    title = _clean_caption_text(heading_candidate or scenes[0].narration, limit=140)
    return SourceScriptPlan(
        input_kind="pdf",
        title=title,
        hook=_clean_caption_text(scenes[0].narration, limit=160),
        scenes=scenes,
        provenance=Provenance(
            source="upload",
            license="tenant-upload",
            upload_id=upload_id,
        ),
    )


def _clean_social_segment(seg: str) -> str:
    s = re.sub(r"^\s*(?:\(\d+/\d+\)|\d+/\d+|\d+[.)])\s*", "", seg.strip())
    s = re.sub(r"https?://\S+", "", s)
    # Strip trailing hashtag clusters, convert remaining inline #topic -> topic
    s = re.sub(r"(?:\s+#[A-Za-z0-9_]+)+\s*$", "", s)
    s = re.sub(r"#([A-Za-z0-9_]+)", r"\1", s)
    s = " ".join(s.split()).strip()
    if s and s[-1] not in ".!?":
        s += "."
    return s


def extract_social_post_source(
    text: str,
    *,
    author_handle: str | None = None,
    platform: str | None = None,
    max_chars: int = 10_000,
    max_scenes: int = 5,
) -> SourceScriptPlan:
    """Normalize a social post or thread into a paced `SourceScriptPlan`."""
    del platform
    cleaned_raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).strip()
    if not cleaned_raw:
        raise SourceInputValidationError("social post text must not be empty")
    if len(cleaned_raw) > max_chars:
        raise SourceInputValidationError(f"social post text exceeds max_chars ({max_chars})")

    raw_parts = re.split(r"\n\s*---\s*\n|\n\s*\n+", cleaned_raw)
    cleaned_parts = [c for p in raw_parts if len(c := _clean_social_segment(p)) >= 4]
    if not cleaned_parts:
        raise SourceInputValidationError("social post contains no spoken content after cleaning")

    sentences: list[str] = []
    if len(cleaned_parts) > 1:
        sentences = cleaned_parts
    else:
        sentences = _split_prose_into_sentences(cleaned_parts[0]) or cleaned_parts

    scenes = _build_scenes_from_sentences(sentences, max_scenes=max_scenes)
    clean_author = author_handle.lstrip("\x40").strip() if author_handle else None
    return SourceScriptPlan(
        input_kind="social_post",
        title=_clean_caption_text(scenes[0].narration, limit=120),
        hook=_clean_caption_text(scenes[0].narration, limit=160),
        scenes=scenes,
        provenance=Provenance(
            source="social_post",
            license="user-supplied-text",
            author=clean_author or None,
        ),
    )


class _DefaultWhisperTranscriber:
    def transcribe_words(self, wav_path: Path, *, language: str | None = "en") -> list[Word]:
        aligner = align_mod.WhisperAligner()
        return aligner.words(wav_path, language=language)


def _extract_16k_mono_wav(src_audio: Path, demuxer: str, dst_wav: Path, *, timeout_s: int) -> None:
    ffmpeg_exe = shutil.which("ffmpeg", path=_scrubbed_env().get("PATH"))
    if not ffmpeg_exe:
        raise SourceInputError("ffmpeg is not installed")
    cmd = [
        ffmpeg_exe,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-i",
        str(src_audio),
        "-vn",
        "-threads",
        "2",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(dst_wav),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s, env=_scrubbed_env())
    except subprocess.TimeoutExpired as exc:
        raise SourceInputError("ffmpeg audio extraction timed out") from exc
    except OutputLimitExceeded as exc:
        raise SourceInputError(f"ffmpeg audio extraction {exc.stream} exceeded limit") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace")
        raise SourceInputValidationError(f"audio decode failed: {stderr[-600:].strip()}")


def _group_words_into_chunks(words: list[Word], *, max_scenes: int) -> list[list[Word]]:
    chunks: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        cur.append(w)
        ends_sent = w.text.endswith((".", "!", "?"))
        if ends_sent or len(cur) >= 8:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)

    while len(chunks) > max_scenes and len(chunks) >= 2:
        # Merge shortest adjacent pair so scene count stays <= max_scenes
        best_i = min(range(len(chunks) - 1), key=lambda i: len(chunks[i]) + len(chunks[i + 1]))
        chunks[best_i] = chunks[best_i] + chunks[best_i + 1]
        del chunks[best_i + 1]
    return chunks


def extract_audio_source(
    audio_path: Path,
    *,
    upload_id: str | None = None,
    transcriber: AudioTranscriber | None = None,
    language: str | None = "en",
    max_scenes: int = 6,
    timeout_s: int = 120,
) -> SourceScriptPlan:
    """Validate an uploaded audio file, transcribe word timings, and pair each segment with matched visuals."""
    path = Path(audio_path)
    if not path.is_file():
        raise SourceInputValidationError("audio file does not exist")
    try:
        family = ingest.sniff_audio(path)
        demuxer = ingest.AUDIO_FAMILY_DEMUXERS[family]
        info = ingest.ffprobe(path, demuxer=demuxer)
    except ingest.UploadRejected as exc:
        raise SourceInputValidationError(str(exc)) from exc

    streams = info.get("streams") or []
    if any(s.get("codec_type") == "video" for s in streams):
        raise SourceInputValidationError("expected an audio upload, but container carries a video stream")
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise SourceInputValidationError("audio upload contains no audio stream")
    codec = str(audio_streams[0].get("codec_name", ""))
    if codec not in ingest.AUDIO_CODECS:
        raise SourceInputValidationError(f"unsupported audio codec: {codec!r}")

    dur_raw = float((info.get("format") or {}).get("duration") or audio_streams[0].get("duration") or 0.0)
    probed_duration_ms = int(round(dur_raw * 1000.0))
    if probed_duration_ms < 200:
        raise SourceInputValidationError("audio upload is too short (< 200 ms)")

    active_transcriber = transcriber if transcriber is not None else _DefaultWhisperTranscriber()
    with tempfile.TemporaryDirectory(prefix=".audio_ingest_") as tmp_dir:
        wav_16k = Path(tmp_dir) / "norm_16k.wav"
        _extract_16k_mono_wav(path, demuxer, wav_16k, timeout_s=timeout_s)
        words = active_transcriber.transcribe_words(wav_16k, language=language)

    if not words:
        raise SourceInputValidationError("no spoken words transcribed from audio upload")

    total_ms = max(probed_duration_ms, words[-1].end_ms + 80)
    chunks = _group_words_into_chunks(words, max_scenes=max(1, max_scenes))

    scenes: list[SourceScene] = []
    cursor = 0
    for idx, chunk in enumerate(chunks):
        s_start = cursor
        if idx == len(chunks) - 1:
            s_end = total_ms
        else:
            midpoint = (chunk[-1].end_ms + chunks[idx + 1][0].start_ms) // 2
            s_end = max(s_start + 300, min(total_ms - (len(chunks) - 1 - idx) * 300, midpoint))
        cursor = s_end

        c_start = max(s_start, min(s_end - 20, chunk[0].start_ms))
        c_end = max(c_start + 20, min(s_end, chunk[-1].end_ms))
        cap_words: list[CaptionWord] = []
        prev_w_end = c_start
        for w in chunk:
            ws = max(prev_w_end, min(c_end - 1, w.start_ms))
            we = max(ws + 1, min(c_end, w.end_ms))
            cap_words.append(CaptionWord(text=w.text[:100], start_ms=ws, end_ms=we))
            prev_w_end = we

        seg_text = " ".join(w.text for w in chunk).strip()
        motif, hits = match_visual_motif(seg_text)
        heading = (hits[0].upper() if hits else motif.upper())[:40]
        scenes.append(
            SourceScene(
                scene_index=idx,
                narration=_clean_caption_text(seg_text, limit=320),
                caption_text=_clean_caption_text(seg_text, limit=180),
                callout_heading=heading,
                motif=motif,
                matched_keywords=hits,
                start_ms=s_start,
                duration_ms=s_end - s_start,
                words=cap_words,
            )
        )

    return SourceScriptPlan(
        input_kind="audio",
        title=_clean_caption_text(scenes[0].narration, limit=120),
        hook=_clean_caption_text(scenes[0].narration, limit=160),
        scenes=scenes,
        provenance=Provenance(
            source="upload",
            license="tenant-upload",
            engine="voiceover",
            upload_id=upload_id,
        ),
        audio_source_path=path,
        audio_duration_ms=total_ms,
    )


class BuiltinSpeechCadenceSynthesizer:
    """Deterministic offline harmonic voice-cadence WAV generator requiring zero external TTS keys."""

    def synthesize_scene_narration(self, text: str, *, scene_index: int, out_path: Path) -> int:
        words = [w for w in text.split() if w.strip()]
        # ~210 ms per word clamped to [1600 ms, 4200 ms] for crisp pacing
        duration_ms = max(1600, min(4200, 350 + 210 * len(words)))
        sr = 44100
        n_samples = int(round(duration_ms * sr / 1000.0))
        pcm = bytearray(n_samples * 2)
        base_f = 175.0 + (scene_index % 4) * 18.0
        word_rate = max(2.0, len(words) / (duration_ms / 1000.0))

        for i in range(n_samples):
            t = i / sr
            fade = min(1.0, i / (0.03 * sr), (n_samples - 1 - i) / (0.04 * sr))
            syllable_env = 0.25 + 0.75 * abs(math.sin(math.pi * word_rate * t))
            sig = (
                0.62 * math.sin(2.0 * math.pi * base_f * t)
                + 0.26 * math.sin(2.0 * math.pi * (base_f * 2.0) * t)
                + 0.12 * math.sin(2.0 * math.pi * (base_f * 3.0) * t)
            )
            sample = int(round(0.27 * fade * syllable_env * sig * 32767.0))
            struct.pack_into("<h", pcm, i * 2, sample)

        with _atomic_sibling_path(out_path) as tmp_wav:
            with wave.open(str(tmp_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(bytes(pcm))
        return duration_ms


def _spread_words_over_window(text: str, start_ms: int, duration_ms: int) -> list[CaptionWord]:
    tokens = [t[:100] for t in text.split() if t.strip()]
    if not tokens:
        return [CaptionWord(text="...", start_ms=start_ms, end_ms=start_ms + max(1, duration_ms))]
    weights = [max(1, len(re.sub(r"[^\w]", "", t))) for t in tokens]
    total_w = sum(weights)
    acc = 0
    out: list[CaptionWord] = []
    end_bound = start_ms + duration_ms
    prev_end = start_ms
    for tok, w in zip(tokens, weights, strict=True):
        ws = max(prev_end, min(end_bound - 1, start_ms + round(duration_ms * acc / total_w)))
        acc += w
        we = max(ws + 1, min(end_bound, start_ms + round(duration_ms * acc / total_w)))
        out.append(CaptionWord(text=tok, start_ms=ws, end_ms=we))
        prev_end = we
    return out


def render_motif_scene_png(
    scene: SourceScene,
    *,
    total_scenes: int,
    width: int,
    height: int,
    out_path: Path,
) -> str:
    """Render a 1080x1920 semantic motif diagram card for `scene` and return its SHA-256."""
    c_top, c_bot, accent = _MOTIF_PALETTES[scene.motif]
    img = Image.new("RGB", (width, height), c_top)
    draw = ImageDraw.Draw(img)

    band_h = max(1, height // 48)
    for y in range(0, height, band_h):
        t = y / max(1, height - 1)
        rgb = (
            int(round(c_top[0] * (1.0 - t) + c_bot[0] * t)),
            int(round(c_top[1] * (1.0 - t) + c_bot[1] * t)),
            int(round(c_top[2] * (1.0 - t) + c_bot[2] * t)),
        )
        draw.rectangle([0, y, width, min(height, y + band_h)], fill=rgb)

    pad_x = width // 9
    box_top = int(height * 0.24)
    box_bot = int(height * 0.62)
    draw.rounded_rectangle(
        [pad_x, box_top, width - pad_x, box_bot],
        radius=36,
        fill=(15, 23, 42),
        outline=accent,
        width=5,
    )

    inner_l, inner_r = pad_x + 70, width - pad_x - 70
    inner_t, inner_b = box_top + 110, box_bot - 90
    cx, cy = (inner_l + inner_r) // 2, (inner_t + inner_b) // 2

    if scene.motif == "finance":
        heights = [0.35, 0.52, 0.68, 0.90]
        bw = (inner_r - inner_l) // 7
        pts: list[tuple[int, int]] = []
        for idx, frac in enumerate(heights):
            bx = inner_l + idx * int(bw * 1.65)
            by = int(inner_b - frac * (inner_b - inner_t))
            draw.rounded_rectangle([bx, by, bx + bw, inner_b], radius=10, fill=accent)
            pts.append((bx + bw // 2, by - 18))
        draw.line(pts, fill=(250, 250, 255), width=6)
    elif scene.motif == "tech":
        for idx in range(3):
            ly = inner_t + idx * ((inner_b - inner_t) // 3)
            draw.rounded_rectangle([inner_l, ly, inner_r, ly + 84], radius=16, outline=accent, width=4)
            draw.ellipse([inner_l + 24, ly + 26, inner_l + 56, ly + 58], fill=accent)
    elif scene.motif == "security":
        for rad in (190, 130, 70):
            draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=accent, width=5)
        draw.rounded_rectangle([cx - 34, cy - 28, cx + 34, cy + 36], radius=10, fill=accent)
    elif scene.motif == "launch":
        arc_pts = [
            (
                int(inner_l + (inner_r - inner_l) * (k / 20.0)),
                int(inner_b - ((k / 20.0) ** 1.5) * (inner_b - inner_t)),
            )
            for k in range(21)
        ]
        draw.line(arc_pts, fill=accent, width=8)
        for mx, my in (arc_pts[5], arc_pts[12], arc_pts[20]):
            draw.ellipse([mx - 14, my - 14, mx + 14, my + 14], fill=(255, 255, 255), outline=accent, width=4)
    elif scene.motif == "science":
        wave_pts = [
            (
                int(inner_l + (inner_r - inner_l) * (k / 40.0)),
                int(cy + 0.35 * (inner_b - inner_t) * math.sin(2.0 * math.pi * (k / 14.0))),
            )
            for k in range(41)
        ]
        draw.line(wave_pts, fill=accent, width=6)
    elif scene.motif == "network":
        nodes = [
            (cx, inner_t + 30),
            (inner_l + 40, cy),
            (inner_r - 40, cy),
            (inner_l + 90, inner_b - 30),
            (inner_r - 90, inner_b - 30),
        ]
        for i_n, n1 in enumerate(nodes):
            for n2 in nodes[i_n + 1 :]:
                draw.line([n1, n2], fill=(71, 85, 105), width=3)
        for nx, ny in nodes:
            draw.ellipse([nx - 20, ny - 20, nx + 20, ny + 20], fill=accent)
    else:
        draw.line([(inner_l, cy - 30), (inner_r, cy - 30)], fill=accent, width=6)
        draw.line([(inner_l, cy + 30), (inner_r - 90, cy + 30)], fill=(148, 163, 184), width=4)

    try:
        font_hdr = ImageFont.truetype(str(render_mod.FONT_PATH), max(24, width // 26))
        font_sub = ImageFont.truetype(str(render_mod.FONT_PATH), max(18, width // 36))
    except OSError:
        font_hdr = ImageFont.load_default()
        font_sub = font_hdr

    badge = f"SCENE {scene.scene_index + 1}/{total_scenes}  |  {scene.motif.upper()}"
    draw.text((pad_x + 36, box_top + 32), badge, fill=accent, font=font_sub)
    if scene.matched_keywords:
        kw_str = "  •  ".join(scene.matched_keywords[:3]).upper()
        draw.text((pad_x + 36, box_bot - 56), kw_str, fill=(226, 232, 240), font=font_hdr)

    with _atomic_sibling_path(out_path) as tmp_png:
        img.save(tmp_png, format="PNG")
    return _sha256_file(out_path)


def _parse_safe_uuid(raw_id: uuid.UUID | str) -> uuid.UUID:
    if isinstance(raw_id, uuid.UUID):
        return raw_id
    if (
        not isinstance(raw_id, str)
        or not raw_id
        or "\x00" in raw_id
        or "/" in raw_id
        or "\\" in raw_id
        or ".." in raw_id
    ):
        raise SourceInputNotFoundError("resource not found")
    try:
        return uuid.UUID(raw_id)
    except ValueError as exc:
        raise SourceInputNotFoundError("resource not found") from exc


def _ensure_no_symlink_inside_root(
    target: Path,
    *,
    resolved_root: Path,
    raw_root: Path | None = None,
) -> Path:
    raw = Path(target)
    if raw.is_symlink():
        raise SourceInputNotFoundError("resource not found")
    rel: Path | None = None
    if not raw.is_absolute():
        rel = raw
    else:
        for base in (resolved_root, *([Path(raw_root)] if raw_root is not None else [])):
            try:
                rel = raw.relative_to(base)
                break
            except ValueError:
                continue
    if rel is not None:
        cur = resolved_root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise SourceInputNotFoundError("resource not found")
    else:
        cur = raw
        probe = cur
        chain: list[Path] = []
        while True:
            chain.append(probe)
            if probe == resolved_root or probe.parent == probe:
                break
            probe = probe.parent
        for anc in reversed(chain):
            if anc.is_symlink():
                raise SourceInputNotFoundError("resource not found")
    resolved = cur.resolve(strict=False)
    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        raise SourceInputNotFoundError("resource not found")
    return resolved


def resolve_tenant_source_upload(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    upload_id: uuid.UUID | str,
    storage_root: Path,
) -> tuple[Upload, Path]:
    """Resolve `upload_id` strictly owned by `tenant_id` with HTTP 404 semantics and symlink confinement."""
    if Path(storage_root).is_symlink():
        raise SourceInputNotFoundError("resource not found")
    resolved_root = Path(storage_root).resolve(strict=False)
    uid = _parse_safe_uuid(upload_id)

    upload = db.get(Upload, uid)
    if (
        upload is None
        or upload.tenant_id != tenant_id
        or upload.deleted_at is not None
        or upload.status != UploadStatus.READY
    ):
        raise SourceInputNotFoundError("resource not found")

    raw_src = ingest.source_path(Path(storage_root), tenant_id, uid)
    checked = _ensure_no_symlink_inside_root(raw_src, resolved_root=resolved_root, raw_root=Path(storage_root))
    if not checked.is_file():
        raise SourceInputNotFoundError("resource not found")
    return upload, checked


def resolve_tenant_source_job(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID | str,
    storage_root: Path,
) -> tuple[Job, Path]:
    """Resolve `job_id` strictly owned by `tenant_id` with HTTP 404 semantics and symlink confinement."""
    if Path(storage_root).is_symlink():
        raise SourceInputNotFoundError("resource not found")
    resolved_root = Path(storage_root).resolve(strict=False)
    uid = _parse_safe_uuid(job_id)

    job = db.get(Job, uid)
    if job is None or job.tenant_id != tenant_id:
        raise SourceInputNotFoundError("resource not found")

    cand = _ensure_no_symlink_inside_root(
        storage.job_dir(Path(storage_root), tenant_id, uid),
        resolved_root=resolved_root,
        raw_root=Path(storage_root),
    )
    return job, cand


def render_source_input_to_video(
    spec: SourceInputSpec,
    *,
    job_dir: Path,
    storage_root: Path | None = None,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    transport: httpx.BaseTransport | None = None,
    transcriber: AudioTranscriber | None = None,
    synthesizer: NarrationSynthesizer | None = None,
    max_scenes: int = 4,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 300,
    max_duration_ms: int | None = None,
    caption_style: CaptionStyle | None = None,
    caption_preset: CaptionPreset | None = None,
    caption_font: CaptionFont | None = None,
    on_stage: Callable[[str], None] | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> SourceVideoRenderResult:
    """Ingest `spec`, build a validated `1080x1920@30fps` `Timeline` with matched visuals, and render `output.mp4`."""
    target_job_dir = Path(job_dir)
    if storage_root is not None:
        if Path(storage_root).is_symlink():
            raise SourceInputNotFoundError("resource not found")
        resolved_root = Path(storage_root).resolve(strict=False)
        target_job_dir = _ensure_no_symlink_inside_root(
            target_job_dir, resolved_root=resolved_root, raw_root=Path(storage_root)
        )

    if on_stage:
        on_stage("script")
    if on_progress:
        on_progress(0.1, f"ingesting {spec.kind} source")

    if isinstance(spec, ArticleUrlSource):
        plan = extract_article_source(spec.url, transport=transport, max_scenes=max_scenes)
    elif isinstance(spec, PdfUploadSource):
        if db is None or tenant_id is None or storage_root is None:
            raise SourceInputNotFoundError("resource not found")
        _, pdf_path = resolve_tenant_source_upload(
            db,
            tenant_id=tenant_id,
            upload_id=spec.upload_id,
            storage_root=storage_root,
        )
        plan = extract_pdf_source(pdf_path, upload_id=spec.upload_id, max_scenes=max_scenes)
    elif isinstance(spec, SocialPostSource):
        plan = extract_social_post_source(
            spec.text,
            author_handle=spec.author_handle,
            platform=spec.platform,
            max_scenes=max_scenes,
        )
    elif isinstance(spec, AudioUploadSource):
        if db is None or tenant_id is None or storage_root is None:
            raise SourceInputNotFoundError("resource not found")
        _, audio_path = resolve_tenant_source_upload(
            db,
            tenant_id=tenant_id,
            upload_id=spec.upload_id,
            storage_root=storage_root,
        )
        plan = extract_audio_source(
            audio_path,
            upload_id=spec.upload_id,
            transcriber=transcriber,
            language=spec.language or "en",
            max_scenes=max_scenes,
        )
    else:
        raise SourceInputValidationError(f"unsupported source input spec: {spec!r}")

    if max_duration_ms is not None and plan.audio_duration_ms is not None and plan.audio_duration_ms > max_duration_ms:
        raise SourceInputValidationError(
            f"audio source is {plan.audio_duration_ms / 1000:.1f}s; plan allows at most {max_duration_ms / 1000:.0f}s"
        )

    assets_dir = target_job_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    active_synth = synthesizer if synthesizer is not None else BuiltinSpeechCadenceSynthesizer()

    if on_stage:
        on_stage("media")
    if on_progress:
        on_progress(0.35, f"building {len(plan.scenes)} matched visual scene(s)")

    assets: list[Asset] = []
    items: list[Item] = []
    cuts: list[CutFx] = []

    n_scenes = len(plan.scenes)
    if plan.input_kind == "audio":
        assert plan.audio_source_path is not None and plan.audio_duration_ms is not None
        fam = ingest.sniff_audio(plan.audio_source_path)
        ext = {"wav": ".wav", "mp3": ".mp3", "isobmff": ".m4a", "flac": ".flac"}[fam]
        aud_rel = f"assets/voiceover_source{ext}"
        aud_dst = target_job_dir / aud_rel
        _hardlink_or_exdev_copy(plan.audio_source_path, aud_dst)
        assets.append(
            Asset(
                id="aud_voiceover",
                kind="audio",
                path=aud_rel,
                sha256=_sha256_file(aud_dst),
                provenance=plan.provenance,
            )
        )
        items.append(AudioClip(asset_id="aud_voiceover", start_ms=0, duration_ms=plan.audio_duration_ms, gain_db=0.0))

        for sc in plan.scenes:
            assert sc.start_ms is not None and sc.duration_ms is not None
            vis_rel = f"assets/scene_{sc.scene_index:02d}_{sc.motif}.png"
            vis_sha = render_motif_scene_png(
                sc,
                total_scenes=n_scenes,
                width=width,
                height=height,
                out_path=target_job_dir / vis_rel,
            )
            vis_id = f"vis_{sc.scene_index:02d}"
            assets.append(
                Asset(
                    id=vis_id,
                    kind="image",
                    path=vis_rel,
                    sha256=vis_sha,
                    provenance=Provenance(source="procedural-motif", license="generated-internal"),
                )
            )
            items.append(
                VisualClip(
                    asset_id=vis_id,
                    start_ms=sc.start_ms,
                    duration_ms=sc.duration_ms,
                    motion="zoom_in" if sc.scene_index % 2 == 0 else "zoom_out",
                )
            )
            if sc.words:
                c_start = sc.words[0].start_ms
                c_end = max(c_start + 50, min(sc.start_ms + sc.duration_ms, sc.words[-1].end_ms))
                items.append(
                    Caption(
                        text=sc.caption_text,
                        start_ms=c_start,
                        duration_ms=c_end - c_start,
                        words=sc.words,
                    )
                )
        total_duration_ms = plan.audio_duration_ms
    else:
        if on_stage:
            on_stage("narration")
        cursor_ms = 0
        for sc in plan.scenes:
            vis_rel = f"assets/scene_{sc.scene_index:02d}_{sc.motif}.png"
            vis_sha = render_motif_scene_png(
                sc,
                total_scenes=n_scenes,
                width=width,
                height=height,
                out_path=target_job_dir / vis_rel,
            )
            vis_id = f"vis_{sc.scene_index:02d}"
            assets.append(
                Asset(
                    id=vis_id,
                    kind="image",
                    path=vis_rel,
                    sha256=vis_sha,
                    provenance=plan.provenance,
                )
            )

            aud_rel = f"assets/narration_{sc.scene_index:02d}.wav"
            aud_dst = target_job_dir / aud_rel
            spoken_ms = active_synth.synthesize_scene_narration(
                sc.narration,
                scene_index=sc.scene_index,
                out_path=aud_dst,
            )
            scene_dur_ms = spoken_ms + 160
            if max_duration_ms is not None and cursor_ms > 0 and cursor_ms + scene_dur_ms > max_duration_ms:
                break
            aud_id = f"aud_{sc.scene_index:02d}"
            assets.append(
                Asset(
                    id=aud_id,
                    kind="audio",
                    path=aud_rel,
                    sha256=_sha256_file(aud_dst),
                    provenance=Provenance(source="tts", license="generated-internal", engine="cadence-synth"),
                )
            )
            items.append(
                VisualClip(
                    asset_id=vis_id,
                    start_ms=cursor_ms,
                    duration_ms=scene_dur_ms,
                    motion="zoom_in" if sc.scene_index % 2 == 0 else "zoom_out",
                )
            )
            items.append(
                AudioClip(
                    asset_id=aud_id,
                    start_ms=cursor_ms + 60,
                    duration_ms=spoken_ms,
                    gain_db=0.0,
                )
            )
            cap_start = cursor_ms + 60
            cap_dur = max(200, spoken_ms - 40)
            items.append(
                Caption(
                    text=sc.caption_text,
                    start_ms=cap_start,
                    duration_ms=cap_dur,
                    words=_spread_words_over_window(sc.caption_text, cap_start, cap_dur),
                )
            )
            cursor_ms += scene_dur_ms
        total_duration_ms = cursor_ms

    # Opening title card & smooth internal CutFx when scenes are >= 1200ms
    first_dur = next(i.duration_ms for i in items if i.type == "visual")
    if first_dur >= 700:
        items.append(
            Card(
                role="text",
                heading=plan.title[:80],
                lines=[plan.input_kind.replace("_", " ").upper()],
                start_ms=80,
                duration_ms=min(1200, first_dur - 160),
            )
        )

    vis_sorted = sorted((i for i in items if i.type == "visual"), key=lambda v: v.start_ms)
    for prev_v, cur_v in zip(vis_sorted, vis_sorted[1:], strict=False):
        if prev_v.duration_ms >= 1000 and cur_v.duration_ms >= 1000:
            cuts.append(CutFx(at_ms=cur_v.start_ms, name="fade", duration_ms=250))

    if on_stage:
        on_stage("timeline")
    if on_progress:
        on_progress(0.6, "writing timeline and captions")

    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=total_duration_ms,
        assets=assets,
        items=items,
        cuts=cuts,
        **({"caption_style": caption_style} if caption_style is not None else {}),
        **({"caption_preset": caption_preset} if caption_preset is not None else {}),
        **({"caption_font": caption_font} if caption_font is not None else {}),
    )
    tl_path = target_job_dir / "timeline.json"
    with _atomic_sibling_path(tl_path) as tmp_tl:
        tmp_tl.write_text(tl.model_dump_json(indent=2) + "\n", encoding="utf-8")

    cues = [
        captions_mod.Cue(
            text=c.text,
            start_ms=c.start_ms,
            duration_ms=c.duration_ms,
            words=tuple((w.text, w.start_ms, w.end_ms) for w in c.words) if c.words else None,
        )
        for c in tl.captions()
    ]
    with _atomic_sibling_path(target_job_dir / "captions.srt") as tmp_srt:
        tmp_srt.write_text(captions_mod.to_srt(cues), encoding="utf-8")
    with _atomic_sibling_path(target_job_dir / "captions.vtt") as tmp_vtt:
        tmp_vtt.write_text(captions_mod.to_vtt(cues), encoding="utf-8")
    script_payload = {
        "title": plan.title,
        "hook": plan.hook,
        "input_kind": plan.input_kind,
        "sentences": [s.narration for s in plan.scenes],
        "search_terms": [kw for s in plan.scenes for kw in s.matched_keywords] or [s.motif for s in plan.scenes],
        "scenes": [s.model_dump(mode="json") for s in plan.scenes],
    }
    with _atomic_sibling_path(target_job_dir / "script.json") as tmp_sc:
        tmp_sc.write_text(json.dumps(script_payload, indent=2) + "\n", encoding="utf-8")

    if on_stage:
        on_stage("render")
    if on_progress:
        on_progress(0.75, "rendering 1080x1920 MP4")

    output_mp4 = target_job_dir / "output.mp4"
    target_job_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".source_ingest_work_", dir=str(target_job_dir.parent)) as work_tmp:
        render_mod.render(tl, target_job_dir, Path(work_tmp), output_mp4, timeout_s=timeout_s)
    verify_summary = render_mod.verify_output(output_mp4, tl, tolerance_ms=150)
    verify_payload = {
        **verify_summary,
        "source_ingest": {
            "input_kind": plan.input_kind,
            "title": plan.title,
            "scene_count": len(plan.scenes),
            "motifs": [s.motif for s in plan.scenes],
        },
    }
    with _atomic_sibling_path(target_job_dir / "verify.json") as tmp_vf:
        tmp_vf.write_text(json.dumps(verify_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return SourceVideoRenderResult(
        input_kind=plan.input_kind,
        plan=plan,
        timeline=tl,
        job_dir=target_job_dir,
        output_mp4=output_mp4,
        verify_summary=verify_payload,
    )
