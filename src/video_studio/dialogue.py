"""Multi-speaker podcast/dialogue videos and AI news scripts (VS-10-011).

Supports two script modes:
- ``dialogue``: two to six speakers with distinct per-speaker voices and turn-by-turn lines.
- ``news``: one anchor or a multi-speaker news desk grounded in verified public ``https://`` news sources
  (supplied directly or fetched from public RSS/Atom feeds with SSRF, redirect, size, and timeout guards).
  Every news script builds a structured description citing all sources and appends a closing ``Sources`` card
  when rendered.

Consent rule: custom/cloned ``voicebox:`` voices require an explicit ``consent_attestation`` confirming the
voice owner's permission. Commercial synthetic voices (Kokoro / eSpeak) need no consent attestation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import wave
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio import voices
from video_studio.config import Settings
from video_studio.providers.base import ProviderError, Script
from video_studio.providers.netguard import https_destination, require_public_https
from video_studio.timeline import Card, Timeline

log = logging.getLogger(__name__)

DialogueMode = Literal["dialogue", "news"]

MAX_SPEAKERS = 6
MIN_DIALOGUE_SPEAKERS = 2
MIN_TURNS = 2
MAX_TURNS = 40
MIN_SPOKEN_CHARS = 20
MAX_SPOKEN_CHARS = 5000
MAX_TURN_CHARS = 300
MAX_VISUAL_NOTE_CHARS = 200
MAX_PAUSE_MS = 5000
MAX_SOURCES = 12
MAX_FEED_URLS = 5
MAX_FEED_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap on fetched feed bodies
FEED_TIMEOUT_S = 10.0
MAX_FEED_REDIRECTS = 3
NEWS_SOURCES_CARD_MS = 4000
MAX_CARD_SOURCES = 8
MIN_CONSENT_CHARS = 10


def validate_voicebox_consent(
    voice: str,
    consent_attestation: str | None,
    *,
    field_name: str = "consent_attestation",
) -> tuple[str, str | None]:
    """Canonical voicebox consent validator shared by dialogue, avatars, and self-avatars."""
    cleaned_voice = (voice or "").strip()
    cleaned_consent = " ".join(consent_attestation.split()).strip() if consent_attestation else None
    if cleaned_voice.startswith("voicebox:"):
        if not _VOICEBOX_RE.match(cleaned_voice):
            raise ValueError("invalid voicebox voice id; expected 'voicebox:<profile_id>'")
        if not cleaned_consent or len(cleaned_consent) < MIN_CONSENT_CHARS:
            raise ValueError(
                f"custom or cloned voicebox voices require {field_name} "
                f"(at least {MIN_CONSENT_CHARS} characters confirming the voice owner's permission)"
            )
    return cleaned_voice, cleaned_consent


_SPEAKER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VOICEBOX_RE = re.compile(r"^voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ESPEAK_VOICE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?(?:\+[mf][1-5])?$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKUP_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 _-]{0,40}?)\s*:\s*(.+?)\s*$")
_NOTE_RE = re.compile(r"\[([^\[\]]+)\]")
_BREAK_RE = re.compile(r"<break\s+(\d+(?:\.\d+)?)\s*(ms|s)\s*/?>", re.IGNORECASE)
_XML_DANGEROUS_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

# Safe curated eSpeak NG voices (commercial-safe generated audio; eSpeak NG runs as an external GPL binary).
ESPEAK_SPEAKER_VOICES: tuple[dict[str, str], ...] = (
    {
        "id": "en-us+f3",
        "name": "US Female (Host)",
        "language": "en-us",
        "language_name": "American English",
        "gender": "female",
    },
    {
        "id": "en-gb+m3",
        "name": "UK Male (Guest)",
        "language": "en-gb",
        "language_name": "British English",
        "gender": "male",
    },
    {"id": "en-us+m3", "name": "US Male", "language": "en-us", "language_name": "American English", "gender": "male"},
    {
        "id": "en-gb+f3",
        "name": "UK Female",
        "language": "en-gb",
        "language_name": "British English",
        "gender": "female",
    },
    {
        "id": "en-us+f2",
        "name": "US Female 2",
        "language": "en-us",
        "language_name": "American English",
        "gender": "female",
    },
    {"id": "en-us+m2", "name": "US Male 2", "language": "en-us", "language_name": "American English", "gender": "male"},
    {"id": "en-us", "name": "US Neutral", "language": "en-us", "language_name": "American English", "gender": "male"},
    {"id": "en-gb", "name": "UK Neutral", "language": "en-gb", "language_name": "British English", "gender": "male"},
)

_ESPEAK_ALLOWED_LANGS = frozenset({"en", "en-us", "en-gb", "es", "fr", "fr-fr", "de", "it", "pt", "pt-br"})


def _clean_text(value: str, *, field: str) -> str:
    if _CONTROL_RE.search(value):
        raise ValueError(f"{field} contains control characters")
    return " ".join(value.split())


def validate_public_https_url(url: str) -> str:
    """Validate URL syntax for a public HTTPS source without making DNS calls (static API validation)."""
    cleaned = url.strip()
    if len(cleaned) > 2048:
        raise ValueError("source URL exceeds 2048 characters")
    try:
        host, _port = https_destination(cleaned)
    except ProviderError as exc:
        raise ValueError(str(exc)) from exc
    host_l = host.lower()
    if host_l in {"localhost", "localhost.localdomain"} or host_l.endswith((".local", ".internal", ".localhost")):
        raise ValueError("source URL must use a public https host")
    # Reject numeric IP literals that are non-global even before DNS resolution.
    import ipaddress

    try:
        ip = ipaddress.ip_address(host_l.strip("[]"))
    except ValueError:
        pass
    else:
        if not ip.is_global:
            raise ValueError("source URL must use a public https host")
    return cleaned


class SpeakerSpec(BaseModel):
    """One speaker in a podcast/dialogue or news script, bound to an explicit voice and pace."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=60)
    voice: str = Field(min_length=2, max_length=80)
    speed: float = Field(default=1.0, ge=voices.MIN_SPEED, le=voices.MAX_SPEED, allow_inf_nan=False)
    role: str | None = Field(default=None, max_length=40)
    accent_color: str | None = Field(default=None, max_length=7)
    # Required when voice uses custom/cloned Voicebox ("voicebox:<profile_id>").
    consent_attestation: str | None = Field(default=None, max_length=500)

    @field_validator("id")
    @classmethod
    def _norm_id(cls, v: str) -> str:
        s = v.strip().lower()
        if not _SPEAKER_ID_RE.match(s):
            raise ValueError("speaker id must start with a letter and use lowercase letters, digits, _ or -")
        return s

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = _clean_text(v, field="speaker name")
        if not cleaned:
            raise ValueError("speaker name cannot be blank")
        return cleaned

    @field_validator("voice")
    @classmethod
    def _clean_voice(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or _CONTROL_RE.search(cleaned):
            raise ValueError("invalid voice id")
        return cleaned

    @field_validator("role")
    @classmethod
    def _clean_role(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = _clean_text(v, field="speaker role")
        return cleaned or None

    @field_validator("accent_color")
    @classmethod
    def _check_color(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not _HEX_COLOR_RE.match(s):
            raise ValueError("accent_color must be a #RRGGBB hex color")
        return s.upper()

    @field_validator("consent_attestation")
    @classmethod
    def _clean_consent(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = _clean_text(v, field="consent_attestation")
        return cleaned or None

    @model_validator(mode="after")
    def _require_consent_for_cloned_voice(self) -> SpeakerSpec:
        validate_voicebox_consent(self.voice, self.consent_attestation, field_name="consent_attestation")
        return self


class DialogueTurn(BaseModel):
    """One spoken line attributed to a declared speaker."""

    model_config = ConfigDict(extra="forbid")

    speaker: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=MAX_TURN_CHARS)
    visual_note: str | None = Field(default=None, max_length=MAX_VISUAL_NOTE_CHARS)
    pause_ms: int = Field(default=0, ge=0, le=MAX_PAUSE_MS)
    source_ids: list[str] = Field(default_factory=list, max_length=MAX_SOURCES)

    @field_validator("speaker")
    @classmethod
    def _norm_speaker(cls, v: str) -> str:
        s = v.strip().lower()
        if not _SPEAKER_ID_RE.match(s):
            raise ValueError("turn speaker must be a valid speaker id")
        return s

    @field_validator("text")
    @classmethod
    def _clean_line(cls, v: str) -> str:
        cleaned = _clean_text(v, field="turn text")
        if not re.search(r"\w", cleaned):
            raise ValueError("turn text must contain spoken words")
        return cleaned

    @field_validator("visual_note")
    @classmethod
    def _clean_note(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = _clean_text(v, field="visual_note")
        return cleaned or None

    @field_validator("source_ids")
    @classmethod
    def _clean_source_ids(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            s = item.strip()
            if s and s not in out:
                out.append(s)
        return out


class NewsSource(BaseModel):
    """A public HTTPS news source cited by a news (or dialogue) script."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default="", max_length=32)
    title: str = Field(min_length=2, max_length=300)
    url: str = Field(min_length=12, max_length=2048)
    publisher: str = Field(min_length=1, max_length=120)
    published_at: str | None = Field(default=None, max_length=64)
    summary: str = Field(default="", max_length=1500)
    retrieved_at: str | None = Field(default=None, max_length=64)
    sha256: str | None = Field(default=None, max_length=64)

    @field_validator("id")
    @classmethod
    def _clean_id(cls, v: str) -> str:
        return v.strip()

    @field_validator("title", "publisher")
    @classmethod
    def _clean_required(cls, v: str) -> str:
        cleaned = _clean_text(v, field="source field")
        if not cleaned:
            raise ValueError("source title and publisher cannot be blank")
        return cleaned

    @field_validator("summary")
    @classmethod
    def _clean_summary(cls, v: str) -> str:
        return _clean_text(v, field="source summary") if v else ""

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        return validate_public_https_url(v)


def normalize_sources(raw_sources: list[NewsSource]) -> list[NewsSource]:
    """Assign deterministic IDs (S1..SN), deduplicate by URL, and populate sha256 provenance."""
    out: list[NewsSource] = []
    seen_urls: set[str] = set()
    used_ids: set[str] = set()
    for src in raw_sources:
        key = src.url.strip()
        if key in seen_urls:
            continue
        seen_urls.add(key)
        sid = src.id
        if not sid or sid in used_ids:
            idx = len(out) + 1
            while f"S{idx}" in used_ids:
                idx += 1
            sid = f"S{idx}"
        used_ids.add(sid)
        digest = src.sha256 or hashlib.sha256(f"{src.url}\n{src.title}\n{src.summary}".encode()).hexdigest()
        out.append(src.model_copy(update={"id": sid, "sha256": digest}))
        if len(out) >= MAX_SOURCES:
            break
    return out


# ---------- Voice catalog & validation ----------


def available_speaker_voices(settings: Settings) -> list[dict[str, str]]:
    """Return speaker voices valid on this server's active TTS provider."""
    if settings.tts_provider == "kokoro":
        return [
            {
                "id": v.id,
                "name": v.name,
                "language": v.language,
                "language_name": v.language_name,
                "gender": v.gender,
            }
            for v in voices.installed(settings)
        ]
    if settings.tts_provider == "espeak":
        return [dict(v) for v in ESPEAK_SPEAKER_VOICES]
    if settings.tts_provider == "fish_audio":
        voice_id = settings.fish_audio_voice or "fish-default"
        return [
            {
                "id": voice_id,
                "name": "Fish Audio Voice",
                "language": "en-us",
                "language_name": "English",
                "gender": "neutral",
            }
        ]
    return [
        {
            "id": settings.deepgram_tts_model,
            "name": "Deepgram Aura Voice",
            "language": "en-us",
            "language_name": "English",
            "gender": "neutral",
        }
    ]


def default_speakers(settings: Settings, mode: DialogueMode = "dialogue") -> list[SpeakerSpec]:
    """Build valid default speakers using voices actually installed on this server."""
    catalog = available_speaker_voices(settings)
    if mode == "news":
        anchor_voice = catalog[0]["id"] if catalog else "en-us+f3"
        co_voice = catalog[1]["id"] if len(catalog) > 1 else anchor_voice
        if len(catalog) > 1:
            return [
                SpeakerSpec(
                    id="anchor", name="Anchor", voice=anchor_voice, speed=1.0, role="anchor", accent_color="#38BDF8"
                ),
                SpeakerSpec(
                    id="analyst",
                    name="Analyst",
                    voice=co_voice,
                    speed=1.0,
                    role="correspondent",
                    accent_color="#F59E0B",
                ),
            ]
        return [
            SpeakerSpec(
                id="anchor", name="Anchor", voice=anchor_voice, speed=1.0, role="anchor", accent_color="#38BDF8"
            )
        ]
    # Dialogue mode prefers one female + one male distinct voice when available.
    first = next((v for v in catalog if v.get("gender") == "female"), catalog[0] if catalog else None)
    second = next(
        (v for v in catalog if v["id"] != (first["id"] if first else "") and v.get("gender") == "male"),
        next((v for v in catalog if v["id"] != (first["id"] if first else "")), first),
    )
    v1 = first["id"] if first else "en-us+f3"
    v2 = second["id"] if second else "en-gb+m3"
    return [
        SpeakerSpec(id="host", name="Host", voice=v1, speed=1.0, role="host", accent_color="#38BDF8"),
        SpeakerSpec(id="guest", name="Guest", voice=v2, speed=1.0, role="guest", accent_color="#F59E0B"),
    ]


def validate_speaker_voice(settings: Settings, speaker: SpeakerSpec, *, tenant_id: object | None = None) -> str | None:
    """Return an error reason if `speaker.voice` cannot run on this server, else None."""
    voice_id = speaker.voice
    if voice_id.startswith("voicebox:"):
        if not _VOICEBOX_RE.match(voice_id):
            return f"speaker {speaker.id!r}: invalid voicebox voice id"
        if not speaker.consent_attestation or len(speaker.consent_attestation) < MIN_CONSENT_CHARS:
            return f"speaker {speaker.id!r}: custom voicebox voice requires consent_attestation"
        return None
    if settings.tts_provider == "kokoro":
        problem = voices.check_choice(settings, voice_id)
        if problem:
            return f"speaker {speaker.id!r}: {problem}"
        return None
    if settings.tts_provider == "espeak":
        if not _ESPEAK_VOICE_RE.match(voice_id):
            return (
                f"speaker {speaker.id!r}: unknown voice for espeak TTS; "
                "GET /v1/dialogues/voices lists the available speaker voices"
            )
        base = voice_id.split("+", 1)[0]
        if base not in _ESPEAK_ALLOWED_LANGS:
            return (
                f"speaker {speaker.id!r}: unsupported espeak voice language; "
                "GET /v1/dialogues/voices lists the available speaker voices"
            )
        return None
    if settings.tts_provider == "fish_audio":
        from video_studio.providers.fish_audio_tts import approved_fish_voice

        try:
            approved_fish_voice(settings, None if voice_id == "fish-default" else voice_id, tenant_id)
        except ProviderError as exc:
            return str(exc)
    return None


def validate_dialogue_bundle(
    settings: Settings,
    *,
    tenant_id: object | None = None,
    mode: DialogueMode,
    speakers: list[SpeakerSpec],
    turns: list[DialogueTurn],
    sources: list[NewsSource],
) -> None:
    """Validate speakers, voices, turn attributions, spoken length, and news source citations."""
    if not speakers:
        raise ValueError("at least one speaker is required")
    if len(speakers) > MAX_SPEAKERS:
        raise ValueError(f"at most {MAX_SPEAKERS} speakers are allowed")
    seen_ids: set[str] = set()
    for spk in speakers:
        if spk.id in seen_ids:
            raise ValueError(f"duplicate speaker id {spk.id!r}")
        seen_ids.add(spk.id)
        if problem := validate_speaker_voice(settings, spk, tenant_id=tenant_id):
            raise ValueError(problem)
    if mode == "dialogue":
        if len(speakers) < MIN_DIALOGUE_SPEAKERS:
            raise ValueError(f"dialogue mode requires at least {MIN_DIALOGUE_SPEAKERS} speakers")
        distinct_voices = {spk.voice for spk in speakers}
        if len(distinct_voices) < MIN_DIALOGUE_SPEAKERS:
            raise ValueError("dialogue mode requires distinct voices for its speakers")
    if len(turns) < MIN_TURNS:
        raise ValueError(f"script must have at least {MIN_TURNS} turns")
    if len(turns) > MAX_TURNS:
        raise ValueError(f"script has {len(turns)} turns; the limit is {MAX_TURNS}")
    spoken_speakers: set[str] = set()
    source_id_set = {s.id for s in sources}
    total_chars = 0
    for idx, turn in enumerate(turns, start=1):
        if turn.speaker not in seen_ids:
            raise ValueError(f"turn {idx}: unknown speaker {turn.speaker!r}")
        spoken_speakers.add(turn.speaker)
        total_chars += len(turn.text)
        for sid in turn.source_ids:
            if sid not in source_id_set:
                raise ValueError(f"turn {idx}: cites unknown source id {sid!r}")
    if total_chars < MIN_SPOKEN_CHARS:
        raise ValueError(f"script must have at least {MIN_SPOKEN_CHARS} spoken characters")
    if total_chars > MAX_SPOKEN_CHARS:
        raise ValueError(f"script must have at most {MAX_SPOKEN_CHARS} spoken characters")
    if mode == "dialogue" and len(spoken_speakers) < MIN_DIALOGUE_SPEAKERS:
        raise ValueError("dialogue mode requires at least 2 distinct speakers to have spoken turns")
    if mode == "news" and not sources:
        raise ValueError("news mode requires at least one public https source (via sources or feed_urls)")


# ---------- Dialogue markup parser ----------


def parse_dialogue_markup(markup: str, speakers: list[SpeakerSpec]) -> list[DialogueTurn]:
    """Parse ``Speaker: Line [visual note] <break 0.5s>`` text into validated ``DialogueTurn`` items."""
    by_key: dict[str, str] = {}
    for spk in speakers:
        by_key[spk.id.lower()] = spk.id
        by_key[spk.name.lower()] = spk.id

    turns: list[DialogueTurn] = []
    for line_no, raw in enumerate(markup.replace("\r\n", "\n").replace("\r", "\n").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        match = _MARKUP_LINE_RE.match(stripped)
        if not match:
            raise ValueError(f"line {line_no}: expected 'Speaker: dialogue line'")
        speaker_label, body = match.group(1).strip().lower(), match.group(2)
        speaker_id = by_key.get(speaker_label)
        if speaker_id is None:
            raise ValueError(f"line {line_no}: unknown speaker {match.group(1).strip()!r}")
        notes = [" ".join(n.split()) for n in _NOTE_RE.findall(body) if n.strip()]
        body = _NOTE_RE.sub(" ", body)
        pause_ms = 0
        for val_s, unit in _BREAK_RE.findall(body):
            ms = round(float(val_s) * 1000) if unit.lower() == "s" else round(float(val_s))
            pause_ms += ms
        if pause_ms > MAX_PAUSE_MS:
            raise ValueError(f"line {line_no}: break total {pause_ms} ms exceeds {MAX_PAUSE_MS} ms limit")
        body = _BREAK_RE.sub(" ", body)
        cleaned = " ".join(body.split())
        if not cleaned:
            raise ValueError(f"line {line_no}: turn has no spoken words")
        note_str = "; ".join(notes)[:MAX_VISUAL_NOTE_CHARS] if notes else None
        turns.append(DialogueTurn(speaker=speaker_id, text=cleaned, visual_note=note_str, pause_ms=pause_ms))
    if not turns:
        raise ValueError("dialogue markup has no turns")
    return turns


def format_dialogue_markup(turns: list[DialogueTurn], speakers: list[SpeakerSpec]) -> str:
    """Format turns back into readable ``Name: text`` lines."""
    names = {s.id: s.name for s in speakers}
    lines: list[str] = []
    for turn in turns:
        label = names.get(turn.speaker, turn.speaker)
        note = f" [{turn.visual_note}]" if turn.visual_note else ""
        brk = f" <break {turn.pause_ms}ms>" if turn.pause_ms else ""
        lines.append(f"{label}: {turn.text}{note}{brk}")
    return "\n\n".join(lines)


# ---------- SSRF-guarded RSS / Atom news feed fetcher ----------


def _strip_html(raw: str) -> str:
    text = _HTML_TAG_RE.sub(" ", raw)
    return " ".join(text.split())


def _norm_date(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(UTC).date().isoformat()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(UTC).date().isoformat()
    except (TypeError, ValueError):
        return s[:32]


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in wanted and child.text and child.text.strip():
            return child.text.strip()
    return ""


def parse_feed_xml(xml_bytes: bytes, feed_url: str, *, retrieved_at: str | None = None) -> list[NewsSource]:
    """Parse RSS 2.0 or Atom XML safely (no DTD/entities) into validated public-HTTPS NewsSource items."""
    if _XML_DANGEROUS_RE.search(xml_bytes):
        raise ProviderError("refusing XML feed containing DOCTYPE or ENTITY declaration", retryable=False)
    try:
        # DTD/ENTITY declarations were explicitly rejected above (no external entities or billion-laughs expansion).
        root = ET.fromstring(xml_bytes)  # noqa: S314
    except ET.ParseError as exc:
        raise ProviderError(f"invalid RSS/Atom feed XML: {exc}", retryable=False) from exc

    fetched_ts = retrieved_at or datetime.now(UTC).isoformat()
    default_pub = (urlsplit(feed_url).hostname or "News Feed").removeprefix("www.")
    root_tag = _local_tag(root.tag)
    sources: list[NewsSource] = []

    if root_tag == "rss" or root_tag == "rdf":
        channel = next((c for c in root if _local_tag(c.tag) == "channel"), root)
        publisher = _strip_html(_child_text(channel, "title"))[:120] or default_pub
        items = [c for c in channel if _local_tag(c.tag) == "item"]
        if not items and root_tag == "rdf":
            items = [c for c in root if _local_tag(c.tag) == "item"]
        for item in items:
            title = _strip_html(_child_text(item, "title"))[:300]
            link = _child_text(item, "link")
            desc = _strip_html(_child_text(item, "description", "encoded", "summary"))[:1500]
            pub_date = _norm_date(_child_text(item, "pubdate", "date", "published"))
            item_pub = _strip_html(_child_text(item, "source"))[:120] or publisher
            if not title or not link:
                continue
            try:
                sources.append(
                    NewsSource(
                        title=title,
                        url=link,
                        publisher=item_pub,
                        published_at=pub_date,
                        summary=desc,
                        retrieved_at=fetched_ts,
                    )
                )
            except ValueError:
                continue
    elif root_tag == "feed":
        publisher = _strip_html(_child_text(root, "title"))[:120] or default_pub
        for entry in (c for c in root if _local_tag(c.tag) == "entry"):
            title = _strip_html(_child_text(entry, "title"))[:300]
            link = ""
            for child in entry:
                if _local_tag(child.tag) == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").strip().lower()
                    if href and rel in {"alternate", ""}:
                        link = href
                        break
                    if href and not link:
                        link = href
            desc = _strip_html(_child_text(entry, "summary", "content"))[:1500]
            pub_date = _norm_date(_child_text(entry, "published", "updated"))
            if not title or not link:
                continue
            try:
                sources.append(
                    NewsSource(
                        title=title,
                        url=link,
                        publisher=publisher,
                        published_at=pub_date,
                        summary=desc,
                        retrieved_at=fetched_ts,
                    )
                )
            except ValueError:
                continue
    else:
        raise ProviderError(f"unsupported feed root element <{root_tag}>", retryable=False)

    return normalize_sources(sources)


def fetch_news_feed(
    feed_url: str,
    *,
    http: httpx.Client | None = None,
    timeout_s: float = FEED_TIMEOUT_S,
    max_bytes: int = MAX_FEED_BYTES,
    check_dns: bool = True,
) -> list[NewsSource]:
    """Fetch one public HTTPS RSS/Atom feed with SSRF checks on every redirect hop, size cap, and timeout."""
    current = validate_public_https_url(feed_url)
    own_client = http is None
    client = http or httpx.Client(
        headers={"User-Agent": "video-studio-news/1.0 (+https://github.com/connorodea/video-studio)"},
        follow_redirects=False,
    )
    try:
        for _hop in range(MAX_FEED_REDIRECTS + 1):
            if check_dns:
                require_public_https(current)
            try:
                with client.stream("GET", current, timeout=timeout_s, follow_redirects=False) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("location")
                        if not loc:
                            raise ProviderError("feed redirect missing Location header", retryable=False)
                        current = validate_public_https_url(urljoin(current, loc))
                        continue
                    if resp.is_error:
                        raise ProviderError(
                            f"news feed returned HTTP {resp.status_code}", retryable=resp.status_code >= 500
                        )
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise ProviderError(f"news feed exceeded {max_bytes} byte limit", retryable=False)
                    return parse_feed_xml(bytes(buf), current)
            except httpx.HTTPError as exc:
                raise ProviderError(f"failed to fetch news feed: {type(exc).__name__}", retryable=True) from exc
        raise ProviderError(f"news feed exceeded {MAX_FEED_REDIRECTS} redirects", retryable=False)
    finally:
        if own_client:
            client.close()


def rank_sources_for_topic(topic: str, sources: list[NewsSource], limit: int = 5) -> list[NewsSource]:
    """Pick the most relevant sources for `topic` by token overlap, breaking ties by feed order."""
    tokens = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", topic)}
    if not tokens:
        return sources[:limit]

    def score(pair: tuple[int, NewsSource]) -> tuple[int, int]:
        idx, src = pair
        haystack = f"{src.title} {src.summary}".lower()
        hits = sum(1 for tok in tokens if tok in haystack)
        return (-hits, idx)

    ordered = sorted(enumerate(sources), key=score)
    return [src for _, src in ordered[:limit]]


def fetch_news_feeds(
    feed_urls: list[str],
    topic: str,
    *,
    http: httpx.Client | None = None,
    limit: int = 5,
    check_dns: bool = True,
) -> list[NewsSource]:
    """Fetch 1..MAX_FEED_URLS RSS/Atom feeds and return ranked, deduplicated NewsSource items."""
    if len(feed_urls) > MAX_FEED_URLS:
        raise ValueError(f"at most {MAX_FEED_URLS} feed_urls are allowed")
    collected: list[NewsSource] = []
    for url in feed_urls:
        collected.extend(fetch_news_feed(url, http=http, check_dns=check_dns))
    normalized = normalize_sources(collected)
    return normalize_sources(rank_sources_for_topic(topic, normalized, limit=limit))


# ---------- Script & cited description generators ----------


def _topic_keywords(topic: str) -> list[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]+", topic) if len(w) > 3]
    return list(dict.fromkeys(words))[:6] or ["studio", "podcast"]


def generate_dialogue_turns(
    topic: str,
    speakers: list[SpeakerSpec],
    *,
    turn_count: int = 6,
) -> tuple[str, list[DialogueTurn]]:
    """Deterministic multi-speaker podcast/dialogue generator (zero network, reproducible)."""
    clean_topic = " ".join(topic.split()).strip().rstrip(".?!")
    count = max(MIN_TURNS, min(turn_count, 12))
    terms = _topic_keywords(clean_topic)
    s0 = speakers[0]
    s1 = speakers[1] if len(speakers) > 1 else speakers[0]
    templates = [
        (s0.id, f"Welcome back! Today we are breaking down {clean_topic}.", f"podcast studio {terms[0]}"),
        (
            s1.id,
            f"Thanks {s0.name}. Most people miss the biggest shift happening in {clean_topic} right now.",
            f"close up speaker {terms[0]}",
        ),
        (
            s0.id,
            f"Walk us through why {clean_topic} matters for everyday builders and creators.",
            f"creators working {terms[-1]}",
        ),
        (
            s1.id,
            f"It comes down to speed and clarity: teams that master {clean_topic} cut wasted work in half.",
            f"workflow team {terms[0]}",
        ),
        (
            s0.id,
            "What is one practical step listeners can try this week to get started?",
            f"notebook checklist {terms[-1]}",
        ),
        (
            s1.id,
            f"Start small, measure one real outcome around {clean_topic}, and iterate from there.",
            f"analytics growth {terms[0]}",
        ),
        (
            s0.id,
            f"That is a concrete takeaway on {clean_topic}. Where do people usually get tripped up?",
            f"discussion microphones {terms[0]}",
        ),
        (
            s1.id,
            "Trying to automate everything on day one instead of validating the core loop first.",
            f"whiteboard diagram {terms[-1]}",
        ),
    ]
    turns: list[DialogueTurn] = []
    for i in range(count):
        if i < len(templates):
            spk_id, text, note = templates[i]
            # Round-robin across 3+ speakers when provided so every speaker participates.
            if len(speakers) > 2:
                spk_id = speakers[i % len(speakers)].id
        else:
            spk = speakers[i % len(speakers)]
            spk_id = spk.id
            text = f"Another angle on {clean_topic} is staying consistent and listening closely to feedback."
            note = f"podcast dialogue {terms[i % len(terms)]}"
        turns.append(DialogueTurn(speaker=spk_id, text=text[:MAX_TURN_CHARS], visual_note=note[:MAX_VISUAL_NOTE_CHARS]))
    return clean_topic[:120], turns


def _first_sentence(text: str, max_len: int = 180) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    m = re.split(r"(?<=[.!?])\s+", cleaned, maxsplit=1)
    first = m[0]
    if len(first) <= max_len:
        return first
    cut = first[: max_len - 1].rsplit(" ", 1)[0]
    return cut.rstrip(",;:-") + "."


def generate_news_turns(
    topic: str,
    speakers: list[SpeakerSpec],
    sources: list[NewsSource],
    *,
    turn_count: int | None = None,
) -> tuple[str, list[DialogueTurn]]:
    """Deterministic source-grounded AI news script generator. Every fact beat cites its source_ids."""
    if not sources:
        raise ValueError("news mode requires at least one source")
    clean_topic = " ".join(topic.split()).strip().rstrip(".?!")
    terms = _topic_keywords(clean_topic)
    turns: list[DialogueTurn] = []

    # Opening headline beat grounded in the top source.
    lead = sources[0]
    turns.append(
        DialogueTurn(
            speaker=speakers[0].id,
            text=f"Here is the latest briefing on {clean_topic}, starting with reporting from {lead.publisher}."[
                :MAX_TURN_CHARS
            ],
            visual_note=f"news desk {terms[0]}"[:MAX_VISUAL_NOTE_CHARS],
            source_ids=[lead.id],
        )
    )

    for idx, src in enumerate(sources[: min(len(sources), 6)]):
        spk = speakers[(idx + 1) % len(speakers)]
        detail = _first_sentence(src.summary) if src.summary else ""
        if detail and detail.lower() != src.title.lower():
            line = f"According to {src.publisher}, {src.title.rstrip('.')}. {detail}"
        else:
            line = f"{src.publisher} reports: {src.title.rstrip('.')}."
        turns.append(
            DialogueTurn(
                speaker=spk.id,
                text=line[:MAX_TURN_CHARS],
                visual_note=f"news headline {terms[idx % len(terms)]}"[:MAX_VISUAL_NOTE_CHARS],
                source_ids=[src.id],
            )
        )

    # Closing attribution beat referencing all used sources.
    all_ids = [s.id for s in sources[: min(len(sources), 6)]]
    closing_spk = speakers[0] if len(speakers) == 1 else speakers[len(turns) % len(speakers)]
    turns.append(
        DialogueTurn(
            speaker=closing_spk.id,
            text=f"That is where {clean_topic} stands today. Full links to every cited source are in the description."[
                :MAX_TURN_CHARS
            ],
            visual_note=f"news broadcast closing {terms[0]}"[:MAX_VISUAL_NOTE_CHARS],
            source_ids=all_ids,
        )
    )

    if turn_count is not None and turn_count >= MIN_TURNS and len(turns) > turn_count:
        # Always preserve opening and closing beats.
        turns = [*turns[: turn_count - 1], turns[-1]]

    title = f"{clean_topic} — News Briefing"[:120]
    return title, turns


def build_news_description(
    title: str,
    speakers: list[SpeakerSpec],
    turns: list[DialogueTurn],
    sources: list[NewsSource],
) -> str:
    """Build the video description text citing every source with publisher, title, date, and HTTPS URL."""
    lines = [title, ""]
    if turns:
        summary_bits = [t.text for t in turns[:2]]
        lines.append(" ".join(summary_bits))
        lines.append("")
    if len(speakers) > 1:
        cast = ", ".join(f"{s.name} ({s.role})" if s.role else s.name for s in speakers)
        lines.append(f"Speakers: {cast}")
        lines.append("")
    if sources:
        # Order by first citation in turns, then any remaining declared sources so nothing is dropped.
        order: list[str] = []
        for turn in turns:
            for sid in turn.source_ids:
                if sid not in order:
                    order.append(sid)
        by_id = {s.id: s for s in sources}
        ordered = [by_id[sid] for sid in order if sid in by_id]
        for s in sources:
            if s not in ordered:
                ordered.append(s)
        lines.append("Sources:")
        for idx, src in enumerate(ordered, start=1):
            date_part = f" ({src.published_at})" if src.published_at else ""
            lines.append(f"- [{idx}] {src.publisher}{date_part}: {src.title} — {src.url}")
    return "\n".join(lines).strip() + "\n"


def add_news_sources_card(tl: Timeline, sources: list[NewsSource]) -> Timeline:
    """Append a closing Sources card to a news video's timeline (same Card primitive as research cards)."""
    if not sources:
        return tl
    visuals = tl.visuals()
    if not visuals:
        return tl
    last = visuals[-1]
    duration = tl.duration_ms + NEWS_SOURCES_CARD_MS
    items = [
        item.model_copy(update={"duration_ms": item.duration_ms + NEWS_SOURCES_CARD_MS}) if item is last else item
        for item in tl.items
    ]
    shown: list[str] = []
    for src in sources[:MAX_CARD_SOURCES]:
        date_part = f" ({src.published_at})" if src.published_at else ""
        label = f"{src.publisher}{date_part}: {src.title}"
        shown.append(label[:72] + ("..." if len(label) > 72 else ""))
    if len(sources) > MAX_CARD_SOURCES:
        shown.append(f"+{len(sources) - MAX_CARD_SOURCES} more in description")
    items.append(
        Card(
            role="sources",
            heading="Sources",
            lines=shown,
            footer="Full source URLs cited in the description.",
            start_ms=tl.duration_ms,
            duration_ms=NEWS_SOURCES_CARD_MS,
        )
    )
    return Timeline.model_validate(
        {**tl.model_dump(), "duration_ms": duration, "items": [i.model_dump() for i in items]}
    )


# ---------- Pipeline bridge ----------


def dialogue_to_script(payload: dict) -> Script:
    """Convert a serialized dialogue job payload into a `providers.base.Script` with per-speaker metadata."""
    title = str(payload.get("title") or "Dialogue")[:120]
    mode = str(payload.get("mode") or "dialogue")
    speakers_raw = payload.get("speakers") or []
    turns_raw = payload.get("turns") or []
    sources_raw = payload.get("sources") or []
    description = str(payload.get("description") or "")
    show_speaker_labels = bool(payload.get("show_speaker_labels", True))

    speaker_voices = {
        s["id"]: {
            "name": s["name"],
            "voice": s["voice"],
            "speed": float(s.get("speed", 1.0)),
            **({"role": s["role"]} if s.get("role") else {}),
            **({"accent_color": s["accent_color"]} if s.get("accent_color") else {}),
        }
        for s in speakers_raw
    }
    sentences = [t["text"] for t in turns_raw]
    turn_speakers = [t["speaker"] for t in turns_raw]
    pauses_ms = [int(t.get("pause_ms") or 0) for t in turns_raw]
    notes = [str(t.get("visual_note") or "") for t in turns_raw]
    scenes = list(range(len(sentences)))
    terms = _topic_keywords(title)

    return Script(
        title=title,
        sentences=sentences,
        search_terms=terms,
        scenes=scenes,
        pauses_ms=pauses_ms,
        lead_ms=0,
        notes=notes,
        speakers=turn_speakers,
        speaker_voices=speaker_voices,
        sources=list(sources_raw) if sources_raw else None,
        dialogue_mode=mode,
        description=description or None,
        show_speaker_labels=show_speaker_labels,
    )


class DialogueScriptProvider:
    """ScriptProvider returning a validated multi-speaker dialogue or AI news script."""

    name = "dialogue"

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def generate(self, topic: str, style: str | None = None) -> Script:
        return dialogue_to_script(self._payload)


def ensure_wav_format(path: Path, *, sample_rate: int, channels: int = 1, sampwidth: int = 2) -> Path:
    """Ensure a synthesized speaker WAV matches the target PCM format before concat_wavs.

    Fast no-op when format already matches; uses ffmpeg via ``run_bounded`` only on mismatch (e.g. mixed TTS engines).
    """
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (channels, sampwidth, sample_rate):
            return path
    from video_studio.proc import run_bounded
    from video_studio.render import _ffmpeg

    tmp = path.with_suffix(".norm.wav")
    cmd = [
        _ffmpeg(), "-hide_banner", "-nostdin", "-y", "-i", str(path),
        "-ac", str(channels), "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(tmp),
    ]  # fmt: skip
    proc = run_bounded(cmd, timeout=60)
    if proc.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise ProviderError(
            f"failed to normalize speaker audio format: {proc.stderr.decode(errors='replace')[-200:]}",
            retryable=False,
        )
    tmp.replace(path)
    return path


def script_summary_json(script: Script) -> dict:
    """Serialize dialogue fields for script.json."""
    out: dict = {}
    if script.speakers is not None:
        out["speakers"] = list(script.speakers)
    if script.speaker_voices is not None:
        out["speaker_voices"] = dict(script.speaker_voices)
    if script.sources is not None:
        out["sources"] = list(script.sources)
    if script.dialogue_mode is not None:
        out["dialogue_mode"] = script.dialogue_mode
    if script.description is not None:
        out["description"] = script.description
    if not script.show_speaker_labels:
        out["show_speaker_labels"] = False
    return out


def parse_json_file(path: str | Path, *, label: str):
    """Read and parse a JSON file for CLI flags (`--speakers-file`, `--turns-file`, `--sources-file`)."""
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"cannot read {label} {p}: {exc}") from exc
    except ValueError as exc:
        raise SystemExit(f"invalid JSON in {label} {p}: {exc}") from exc
