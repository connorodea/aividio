"""Talking AI avatar presenter engine: commercial-licensed stock & consented custom avatars (VS-10-004).

Design guarantees:
- Commercial-license models and assets only: first-party Apache-2.0 procedural stock avatars and local
  audio-driven viseme lip-sync (`native_lipsync`), plus optional tenant-supplied commercial HTTP
  adapters (`musetalk_http` MIT, `heygen_api` Commercial API). Non-commercial models (`wav2lip`,
  `sadtalker`) are explicitly rejected.
- Consent enforcement: custom avatars require a structured, timezone-aware recorded consent
  attestation from the depicted person; custom/cloned `voicebox:` voices reuse `video_studio.voicebox`
  and enforce the VS-10-011 consent attestation rule (>= 10 chars).
- Anti-impersonation: rejects public-figure impersonation attempts across avatar names, descriptions,
  consent subjects, and scripts.
- Mandatory disclosure & provenance: every rendered avatar MP4 embeds AI-generated disclosure metadata
  inside the MP4 container tags (verified by `ffprobe`), draws a visible disclosure watermark pill on
  every frame, and writes `metadata.json` + `provenance.json` + `captions.srt` + `preview.png`.
- Thread-safe subprocesses: every `ffmpeg`/`ffprobe` invocation uses `video_studio.proc.run_bounded`
  with process-group isolation and bounded pipes.
"""

from __future__ import annotations

import array
import base64
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import shutil
import struct
import uuid
import wave
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import voicebox
from video_studio.config import Settings
from video_studio.db import AvatarProviderConnection, AvatarScene, CustomAvatar
from video_studio.dialogue import MIN_CONSENT_CHARS, validate_voicebox_consent
from video_studio.dubbing import ConsentAttestation
from video_studio.proc import run_bounded
from video_studio.providers import netguard
from video_studio.tenant_secrets import open_, seal

# ---------- Constants & Validation ----------

DEFAULT_WATERMARK_TEXT = "AI-GENERATED PRESENTER"
AI_DISCLOSURE_LABEL = "AI-generated talking avatar presenter"
AI_DISCLOSURE_STATEMENT = (
    "AI-generated avatar video (Video Studio). Synthetic talking presenter rendered via lip-sync; "
    "not a real camera recording."
)
ALLOWED_ARTIFACT_NAMES = frozenset({"output.mp4", "preview.png", "metadata.json", "provenance.json", "captions.srt"})

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_KOKORO_VOICE_RE = re.compile(r"^[a-z][fm]_[a-z0-9]{1,40}$")
_STOCK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
_DISCLOSURE_REQUIRED_TOKENS = ("ai", "synthetic", "virtual", "generated", "avatar")

# Non-commercial lip-sync models that MUST NOT be used for commercial output.
NON_COMMERCIAL_PROVIDERS: dict[str, str] = {
    "wav2lip": "Wav2Lip pretrained weights are non-commercial (NC) only; commercial output is prohibited",
    "wav2lip_gan": "Wav2Lip-GAN pretrained weights are non-commercial (NC) only; commercial output is prohibited",
    "sadtalker": "SadTalker pretrained checkpoints carry non-commercial restrictions; commercial output is prohibited",
    "liveportrait_nc": "non-commercial lip-sync weights are prohibited",
}

# Impersonation phrases and high-profile public figures blocked from likeness/impersonation cloning.
_IMPERSONATION_PHRASE_RE = re.compile(
    r"\b("
    r"impersonat(?:e|ing|ion|or)"
    r"|deepfake(?:\s+of)?"
    r"|pretend(?:ing)?\s+to\s+be"
    r"|pose\s+as"
    r"|masquerad(?:e|ing)\s+as"
    r"|unauthorized\s+clone"
    r"|fake\s+(?:president|senator|celebrity|politician|ceo)"
    r")\b",
    re.IGNORECASE,
)

_PUBLIC_FIGURE_NAMES: tuple[str, ...] = (
    "donald trump",
    "joe biden",
    "barack obama",
    "kamala harris",
    "taylor swift",
    "elon musk",
    "mark zuckerberg",
    "jeff bezos",
    "bill gates",
    "sam altman",
    "oprah winfrey",
    "beyonce",
    "tom cruise",
    "scarlett johansson",
    "morgan freeman",
    "david attenborough",
    "vladimir putin",
    "xi jinping",
    "narendra modi",
    "keir starmer",
    "emmanuel macron",
    "pope francis",
    "mrbeast",
    "joe rogan",
)
_PUBLIC_FIGURE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for name in _PUBLIC_FIGURE_NAMES) + r")\b",
    re.IGNORECASE,
)

# Optional test hook for mocking external commercial lip-sync providers without real network calls.
_test_lipsync_transport: httpx.BaseTransport | None = None


class AvatarError(RuntimeError):
    """Base error for avatar operations."""


class AvatarValidationError(AvatarError, ValueError):
    """HTTP 422 validation / policy / license / consent error."""


class AvatarNotFoundError(AvatarError, LookupError):
    """HTTP 404 resource not found (including cross-tenant isolation)."""


class AvatarApprovalRequiredError(AvatarError):
    """HTTP 403/422 external provider call attempted without tenant credentials and explicit approval."""


# ---------- Commercial Lip-Sync Provider Catalog ----------


@dataclass(frozen=True)
class LipSyncProviderSpec:
    id: str
    name: str
    license: str
    commercial_output_allowed: bool
    requires_external_credentials: bool
    requires_explicit_approval: bool
    description: str
    default_base_url: str | None = None

    def to_dict(self, *, conn: AvatarProviderConnection | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "license": self.license,
            "commercial_output_allowed": self.commercial_output_allowed,
            "requires_external_credentials": self.requires_external_credentials,
            "requires_explicit_approval": self.requires_explicit_approval,
            "description": self.description,
            "default_base_url": self.default_base_url,
            "configured": (not self.requires_external_credentials) or (conn is not None),
            "approved_for_live_calls": (not self.requires_explicit_approval)
            or bool(conn is not None and conn.approved_for_live_calls),
            "cost_per_minute_usd": conn.cost_per_minute_usd if conn is not None else None,
        }


LIPSYNC_PROVIDERS: dict[str, LipSyncProviderSpec] = {
    "native_lipsync": LipSyncProviderSpec(
        id="native_lipsync",
        name="Native Viseme Lip-Sync (Local)",
        license="Apache-2.0",
        commercial_output_allowed=True,
        requires_external_credentials=False,
        requires_explicit_approval=False,
        description=(
            "Built-in local audio-driven viseme lip-sync engine (Pillow + FFmpeg). "
            "Commercially cleared, zero external API calls, deterministic H.264/AAC output."
        ),
    ),
    "musetalk_http": LipSyncProviderSpec(
        id="musetalk_http",
        name="MuseTalk Self-Hosted HTTP API",
        license="MIT",
        commercial_output_allowed=True,
        requires_external_credentials=True,
        requires_explicit_approval=True,
        description=(
            "Bring-your-own MuseTalk (MIT license) lip-sync server over HTTPS with SSRF netguard "
            "and explicit per-render approval."
        ),
    ),
    "heygen_api": LipSyncProviderSpec(
        id="heygen_api",
        name="HeyGen Commercial API",
        license="Commercial API (HeyGen Terms)",
        commercial_output_allowed=True,
        requires_external_credentials=True,
        requires_explicit_approval=True,
        description=("HeyGen commercial avatar lip-sync API using tenant-supplied API key and explicit approval."),
        default_base_url="https://api.heygen.com",
    ),
}


# ---------- First-Party Commercially Licensed Stock Avatar Catalog ----------


@dataclass(frozen=True)
class StockAvatarSpec:
    id: str
    name: str
    role: str
    description: str
    default_voice: str
    gender: Literal["female", "male"]
    style_preset: str
    license: str
    commercial_output_allowed: bool
    is_real_person: bool
    requires_consent: bool
    skin: str
    skin_shadow: str
    hair: str
    shirt: str
    accent: str
    bg_top: str
    bg_bottom: str
    glasses: bool = False
    hair_style: Literal["long", "short", "bob", "wavy"] = "short"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": "stock",
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "default_voice": self.default_voice,
            "gender": self.gender,
            "style_preset": self.style_preset,
            "license": self.license,
            "commercial_output_allowed": self.commercial_output_allowed,
            "is_real_person": self.is_real_person,
            "requires_consent": self.requires_consent,
            "palette": {
                "accent": self.accent,
                "bg_top": self.bg_top,
                "bg_bottom": self.bg_bottom,
            },
        }


STOCK_AVATARS: dict[str, StockAvatarSpec] = {
    "aria-studio": StockAvatarSpec(
        id="aria-studio",
        name="Aria",
        role="Tech & Product Presenter",
        description="Clean studio portrait presenter for product launches, tutorials, and explainers.",
        default_voice="af_bella",
        gender="female",
        style_preset="studio_slate",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#E8B89A",
        skin_shadow="#C99474",
        hair="#261C1A",
        shirt="#1E293B",
        accent="#38BDF8",
        bg_top="#0F172A",
        bg_bottom="#1E293B",
        glasses=False,
        hair_style="long",
    ),
    "marcus-desk": StockAvatarSpec(
        id="marcus-desk",
        name="Marcus",
        role="Business & Finance Anchor",
        description="Executive studio anchor suited for market briefs, B2B decks, and announcements.",
        default_voice="am_adam",
        gender="male",
        style_preset="studio_navy",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#8D5A3C",
        skin_shadow="#6E4229",
        hair="#18181B",
        shirt="#172554",
        accent="#F59E0B",
        bg_top="#0B1120",
        bg_bottom="#1E3A5F",
        glasses=True,
        hair_style="short",
    ),
    "elena-brief": StockAvatarSpec(
        id="elena-brief",
        name="Elena",
        role="Science & Research Explainer",
        description="Warm editorial host for educational shorts, summaries, and research breakdowns.",
        default_voice="bf_emma",
        gender="female",
        style_preset="studio_teal",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#F0CBB1",
        skin_shadow="#D5A98C",
        hair="#5C3A21",
        shirt="#115E59",
        accent="#2DD4BF",
        bg_top="#042F2E",
        bg_bottom="#134E4A",
        glasses=True,
        hair_style="bob",
    ),
    "devon-creator": StockAvatarSpec(
        id="devon-creator",
        name="Devon",
        role="Creator & Review Host",
        description="Energetic creator-style presenter for short-form hooks, tips, and app walkthroughs.",
        default_voice="am_michael",
        gender="male",
        style_preset="studio_amber",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#C6865C",
        skin_shadow="#A46741",
        hair="#1F1A17",
        shirt="#292524",
        accent="#FB923C",
        bg_top="#1C1917",
        bg_bottom="#431407",
        glasses=False,
        hair_style="wavy",
    ),
    "priya-coach": StockAvatarSpec(
        id="priya-coach",
        name="Priya",
        role="Education & Coaching Guide",
        description="Approachable course instructor presenter for training modules and onboarding clips.",
        default_voice="af_sarah",
        gender="female",
        style_preset="studio_indigo",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#B87A54",
        skin_shadow="#955D3C",
        hair="#141115",
        shirt="#312E81",
        accent="#A78BFA",
        bg_top="#1E1B4B",
        bg_bottom="#312E81",
        glasses=False,
        hair_style="long",
    ),
    "kenji-news": StockAvatarSpec(
        id="kenji-news",
        name="Kenji",
        role="Documentary & News Desk",
        description="Composed broadcast presenter for news roundups, briefings, and documentary intros.",
        default_voice="bm_george",
        gender="male",
        style_preset="studio_graphite",
        license="Apache-2.0 (Video Studio First-Party Synthetic)",
        commercial_output_allowed=True,
        is_real_person=False,
        requires_consent=False,
        skin="#E5BA96",
        skin_shadow="#C69772",
        hair="#171717",
        shirt="#27272A",
        accent="#F43F5E",
        bg_top="#18181B",
        bg_bottom="#27272A",
        glasses=False,
        hair_style="short",
    ),
}


def list_stock_avatars() -> list[dict[str, Any]]:
    return [STOCK_AVATARS[k].to_dict() for k in sorted(STOCK_AVATARS)]


def get_stock_avatar(avatar_id: str) -> StockAvatarSpec:
    spec = STOCK_AVATARS.get(avatar_id)
    if spec is None:
        raise AvatarNotFoundError(f"stock avatar not found: {avatar_id}")
    return spec


# ---------- Consent, Policy & License Guards ----------


class AvatarConsentAttestation(BaseModel):
    """Verifiable recorded consent attestation from the depicted individual for a custom avatar."""

    model_config = ConfigDict(extra="forbid")

    subject_name: str = Field(min_length=1, max_length=160)
    attested_by: str = Field(min_length=1, max_length=160)
    attested_at: str = Field(min_length=10, max_length=64)
    scope: str = Field(min_length=MIN_CONSENT_CHARS, max_length=500)
    confirmed: bool = True

    @field_validator("subject_name", "attested_by", "scope")
    @classmethod
    def _clean_fields(cls, value: str) -> str:
        cleaned = " ".join(value.split()).strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("attested_at")
    @classmethod
    def _check_tz_iso(cls, value: str) -> str:
        raw = value.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("attested_at must be a valid ISO-8601 timestamp") from exc
        if dt.tzinfo is None:
            raise ValueError("attested_at must include a timezone offset (e.g. Z or +00:00)")
        return dt.astimezone(UTC).isoformat()

    @field_validator("confirmed")
    @classmethod
    def _must_be_confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("consent_attestation.confirmed must be true")
        return True

    @model_validator(mode="after")
    def _validate_canonical_consent(self) -> AvatarConsentAttestation:
        self.to_consent_attestation()
        return self

    def to_consent_attestation(self) -> ConsentAttestation:
        """Project onto the canonical shared `video_studio.dubbing.ConsentAttestation` model."""
        return ConsentAttestation(
            attested=self.confirmed,
            speaker_name=self.subject_name,
            rights_holder=self.attested_by,
            statement=self.scope,
            scope="custom-avatar-likeness",
        )

    def canonical_dict(self) -> dict[str, Any]:
        payload = {
            "subject_name": self.subject_name,
            "attested_by": self.attested_by,
            "attested_at": self.attested_at,
            "scope": self.scope,
            "confirmed": True,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        return {**payload, "sha256": digest}


def check_public_figure_impersonation(*texts: str | None) -> None:
    """Reject attempts to impersonate real public figures or create unauthorized deepfakes."""
    for raw in texts:
        if not raw:
            continue
        text = " ".join(str(raw).split())
        if _IMPERSONATION_PHRASE_RE.search(text):
            raise AvatarValidationError(
                "impersonation of public figures or unauthorized deepfake content is prohibited"
            )
        match = _PUBLIC_FIGURE_RE.search(text)
        if match:
            raise AvatarValidationError(
                f"impersonation of public figures is prohibited ({match.group(0)!r} is not permitted)"
            )


def validate_lipsync_provider(provider_id: str) -> LipSyncProviderSpec:
    """Ensure the selected lip-sync provider is supported and allows commercial output."""
    key = (provider_id or "").strip().lower()
    if key in NON_COMMERCIAL_PROVIDERS:
        raise AvatarValidationError(NON_COMMERCIAL_PROVIDERS[key])
    spec = LIPSYNC_PROVIDERS.get(key)
    if spec is None:
        allowed = ", ".join(sorted(LIPSYNC_PROVIDERS))
        raise AvatarValidationError(f"unsupported lip-sync provider {provider_id!r}; commercial providers: {allowed}")
    if not spec.commercial_output_allowed:
        raise AvatarValidationError(f"lip-sync provider {provider_id!r} does not allow commercial output")
    return spec


def validate_voice_and_consent(
    voice: str,
    voice_consent_attestation: str | None,
    *,
    settings: Settings | None = None,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    verify_voicebox_live: bool = False,
) -> tuple[str, str | None]:
    """Validate voice id and enforce VS-10-011 consent rules for custom/cloned `voicebox:` profiles."""
    cleaned_voice = (voice or "").strip()
    cleaned_consent = " ".join(voice_consent_attestation.split()).strip() if voice_consent_attestation else None
    if cleaned_voice.startswith(voicebox.PREFIX):
        pid = voicebox.profile_id_of(cleaned_voice)
        if pid is None:
            raise AvatarValidationError("invalid voicebox voice id; expected 'voicebox:<profile_id>'")
        try:
            cleaned_voice, cleaned_consent = validate_voicebox_consent(
                cleaned_voice, cleaned_consent, field_name="voice_consent_attestation"
            )
        except ValueError as exc:
            raise AvatarValidationError(str(exc)) from exc
        if verify_voicebox_live and settings is not None and db is not None and tenant_id is not None:
            problem = voicebox.check_choice(settings, db, tenant_id, cleaned_voice)
            if problem:
                raise AvatarValidationError(problem)
        return cleaned_voice, cleaned_consent
    if not _KOKORO_VOICE_RE.match(cleaned_voice):
        raise AvatarValidationError(
            f"invalid voice id {voice!r}; use a commercial Kokoro voice (e.g. 'af_bella') or 'voicebox:<profile_id>'"
        )
    return cleaned_voice, cleaned_consent


def validate_watermark_text(text: str | None) -> str:
    """Every avatar video MUST carry a non-empty AI-generated disclosure watermark."""
    cleaned = " ".join((text or DEFAULT_WATERMARK_TEXT).split()).strip()
    if not cleaned:
        raise AvatarValidationError("watermark_text cannot be empty; AI-generated disclosure is mandatory")
    if len(cleaned) > 80:
        raise AvatarValidationError("watermark_text must be at most 80 characters")
    lower = cleaned.lower()
    if not any(tok in lower for tok in _DISCLOSURE_REQUIRED_TOKENS):
        raise AvatarValidationError(
            "watermark_text must indicate AI/synthetic origin (include 'AI', 'synthetic', 'virtual', or 'avatar')"
        )
    return cleaned


def validate_hex_color(value: str | None, default: str = "#111827") -> str:
    raw = (value or default).strip()
    if not _HEX_COLOR_RE.match(raw):
        raise AvatarValidationError(f"invalid hex color {value!r}; expected #RRGGBB")
    return raw.upper()


def normalize_provider_url(raw: str) -> str:
    """Normalize and SSRF-validate an HTTPS URL for an external commercial lip-sync provider."""
    url = (raw or "").strip()
    if not url or len(url) > 500:
        raise AvatarValidationError("base_url must be 1..500 characters")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise AvatarValidationError("external lip-sync provider base_url must use https://")
    if not parts.hostname:
        raise AvatarValidationError("external lip-sync provider base_url has no hostname")
    if parts.username or parts.password:
        raise AvatarValidationError("do not embed credentials in base_url; pass api_key separately")
    if parts.query or parts.fragment:
        raise AvatarValidationError("base_url must not contain query parameters or fragments")
    host = parts.hostname.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise AvatarValidationError("external lip-sync provider base_url must target a public host")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise AvatarValidationError("refusing non-public IP address for external lip-sync provider")
    port = parts.port or 443
    try:
        netguard.public_addresses(host, port)
    except Exception as exc:
        raise AvatarValidationError(str(exc)) from exc
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port != 443 else "")
    return urlunsplit(("https", netloc, parts.path.rstrip("/"), "", ""))


# ---------- Storage & Cost Estimation ----------


def avatars_root(data_dir: Path) -> Path:
    root = data_dir / "avatars"
    root.mkdir(parents=True, exist_ok=True)
    return root


def tenant_avatar_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    d = avatars_root(data_dir) / str(tenant_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def custom_avatar_dir(data_dir: Path, tenant_id: uuid.UUID, avatar_id: uuid.UUID) -> Path:
    d = tenant_avatar_dir(data_dir, tenant_id) / "custom" / str(avatar_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def scene_render_dir(data_dir: Path, tenant_id: uuid.UUID, scene_id: uuid.UUID) -> Path:
    d = tenant_avatar_dir(data_dir, tenant_id) / "scenes" / str(scene_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_custom_portrait(
    data_dir: Path,
    tenant_id: uuid.UUID,
    avatar_id: uuid.UUID,
    image_bytes: bytes,
) -> tuple[str, str]:
    """Validate, sanitize (re-encode to PNG via Pillow), and persist a tenant-private portrait image."""
    if not image_bytes or len(image_bytes) > 10 * 1024 * 1024:
        raise AvatarValidationError("portrait image must be between 1 byte and 10 MiB")
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img.load()
            if img.width < 64 or img.height < 64:
                raise AvatarValidationError("portrait image must be at least 64x64 pixels")
            if img.width > 4096 or img.height > 4096:
                raise AvatarValidationError("portrait image must be at most 4096x4096 pixels")
            clean = ImageOps.exif_transpose(img).convert("RGB")
            clean = ImageOps.fit(clean, (720, 720), Image.Resampling.LANCZOS)
    except AvatarValidationError:
        raise
    except Exception as exc:
        raise AvatarValidationError(f"portrait image could not be decoded: {exc}") from exc

    out_dir = custom_avatar_dir(data_dir, tenant_id, avatar_id)
    out_path = out_dir / "portrait.png"
    buf = io.BytesIO()
    clean.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    tmp = out_path.with_suffix(".png.tmp")
    tmp.write_bytes(png_bytes)
    os.replace(tmp, out_path)
    sha = hashlib.sha256(png_bytes).hexdigest()
    rel = str(out_path.relative_to(data_dir))
    return rel, sha


def decode_image_b64(raw_b64: str) -> bytes:
    """Decode raw base64 or data-URI base64 portrait payload."""
    data = (raw_b64 or "").strip()
    if data.startswith("data:") and "," in data:
        data = data.split(",", 1)[1]
    try:
        return base64.b64decode(data, validate=True)
    except Exception as exc:
        raise AvatarValidationError("image_base64 is not valid base64") from exc


def estimate_avatar_scene(
    script: str,
    speed: float,
    provider_id: str,
    conn: AvatarProviderConnection | None = None,
) -> dict[str, Any]:
    """Dynamically estimate duration and cost from script words and tenant-configured rates (no fixed prices)."""
    words = [w for w in re.split(r"\s+", script.strip()) if w]
    words_per_sec = max(1.0, 2.6 * float(speed or 1.0))
    estimated_duration_s = round(max(1.8, len(words) / words_per_sec + 0.4), 2)
    spec = validate_lipsync_provider(provider_id)
    if not spec.requires_external_credentials:
        return {
            "word_count": len(words),
            "estimated_duration_s": estimated_duration_s,
            "cost_usd": 0.0,
            "pricing_source": "local_native",
            "cost_note": "local native lip-sync compute (no per-minute external API charge)",
        }
    if conn is not None and conn.cost_per_minute_usd is not None:
        est_cost = round((estimated_duration_s / 60.0) * float(conn.cost_per_minute_usd), 6)
        return {
            "word_count": len(words),
            "estimated_duration_s": estimated_duration_s,
            "cost_usd": est_cost,
            "pricing_source": "tenant_provider_config",
            "cost_note": f"computed from tenant configured rate (${conn.cost_per_minute_usd}/min)",
        }
    return {
        "word_count": len(words),
        "estimated_duration_s": estimated_duration_s,
        "cost_usd": None,
        "pricing_source": "unconfigured",
        "cost_note": "configure cost_per_minute_usd on your provider connection to estimate spend",
    }


# ---------- Disclosure & Provenance Builders ----------


def build_disclosure_metadata(
    *,
    avatar_id: str,
    avatar_kind: str,
    avatar_name: str,
    lipsync_provider: str,
    lipsync_license: str,
    voice: str,
    watermark_text: str,
    consent_recorded: bool,
    consent_sha256: str | None = None,
    voice_consent_sha256: str | None = None,
    output_sha256: str | None = None,
) -> dict[str, Any]:
    """Build mandatory AI-generated disclosure metadata attached to every avatar video."""
    return {
        "ai_generated": True,
        "disclosed": True,
        "label": AI_DISCLOSURE_LABEL,
        "statement": AI_DISCLOSURE_STATEMENT,
        "synthetic_visual": True,
        "synthetic_audio": True,
        "avatar_id": avatar_id,
        "avatar_kind": avatar_kind,
        "avatar_name": avatar_name,
        "lipsync_provider": lipsync_provider,
        "lipsync_license": lipsync_license,
        "commercial_output_allowed": True,
        "voice": voice,
        "watermark_applied": True,
        "watermark_text": watermark_text,
        "consent_recorded": consent_recorded,
        "consent_sha256": consent_sha256,
        "voice_consent_sha256": voice_consent_sha256,
        "output_sha256": output_sha256,
        "standard": "video-studio.ai-disclosure.v1",
        "generated_at": datetime.now(UTC).isoformat(),
    }


def build_provenance_record(
    *,
    scene_id: uuid.UUID,
    tenant_id: uuid.UUID,
    avatar_id: str,
    avatar_kind: str,
    avatar_license: str,
    lipsync_provider: str,
    lipsync_license: str,
    script_sha256: str,
    audio_sha256: str,
    output_sha256: str,
    watermark_text: str,
    consent_sha256: str | None = None,
    voice_consent_sha256: str | None = None,
) -> dict[str, Any]:
    """Build cryptographic provenance record binding inputs, provider license, consent, and output bytes."""
    body = {
        "schema": "video-studio.avatar-provenance.v1",
        "scene_id": str(scene_id),
        "tenant_id": str(tenant_id),
        "scene_type": "avatar",
        "avatar_id": avatar_id,
        "avatar_kind": avatar_kind,
        "avatar_license": avatar_license,
        "lipsync_provider": lipsync_provider,
        "lipsync_license": lipsync_license,
        "commercial_output_allowed": True,
        "script_sha256": script_sha256,
        "audio_sha256": audio_sha256,
        "output_sha256": output_sha256,
        "watermark_applied": True,
        "watermark_text": watermark_text,
        "consent_sha256": consent_sha256,
        "voice_consent_sha256": voice_consent_sha256,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    provenance_sha256 = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    return {**body, "provenance_sha256": provenance_sha256}


# ---------- Audio Synthesis & Word Timing ----------


def _split_words_with_timing(script: str, total_ms: int) -> list[dict[str, Any]]:
    words = [w for w in re.split(r"\s+", script.strip()) if w]
    if not words:
        return []
    weights = [
        max(2, len(re.sub(r"[^\w]", "", w))) + (3 if w[-1:] in ".!?" else 1 if w[-1:] in ",;:" else 0) for w in words
    ]
    total_weight = sum(weights)
    lead_ms = min(150, total_ms // 10)
    usable_ms = max(200, total_ms - lead_ms - min(150, total_ms // 10))
    cursor = lead_ms
    timed: list[dict[str, Any]] = []
    for i, (word, wt) in enumerate(zip(words, weights, strict=True)):
        dur = max(80, round(usable_ms * wt / total_weight))
        end = min(total_ms, cursor + dur) if i < len(words) - 1 else min(total_ms, max(cursor + 80, total_ms - 80))
        timed.append({"text": word, "start_ms": cursor, "end_ms": max(cursor + 50, end)})
        cursor = end
    return timed


def _synthesize_formant_wav(script: str, voice: str, speed: float, out_wav: Path) -> tuple[int, list[dict[str, Any]]]:
    """Deterministic local voiced speech-cadence WAV synthesizer (44.1 kHz, 16-bit mono PCM).

    Produces clear audible multi-formant speech syllables with natural word pauses and intonation
    so the lip-sync engine receives real dynamic speech envelopes with zero external API keys.
    """
    sample_rate = 44100
    words = [w for w in re.split(r"\s+", script.strip()) if w]
    if not words:
        words = ["Hello."]
    is_male = len(voice) >= 2 and voice[1] == "m"
    base_f0 = 132.0 if is_male else 212.0
    words_per_sec = max(1.2, 2.5 * float(speed or 1.0))
    duration_s = max(2.0, min(60.0, len(words) / words_per_sec + 0.45))
    total_ms = round(duration_s * 1000)
    timed = _split_words_with_timing(script, total_ms)

    n_samples = int(round(duration_s * sample_rate))
    samples = array.array("h", [0] * n_samples)

    # Map each timed word into voiced syllable bursts with vowel-varied formants.
    for w_idx, w in enumerate(timed):
        s_idx = max(0, int(w["start_ms"] * sample_rate / 1000))
        e_idx = min(n_samples, int(w["end_ms"] * sample_rate / 1000))
        span = max(1, e_idx - s_idx)
        syllables = max(1, min(4, (len(w["text"]) + 2) // 3))
        syl_len = max(1, span // syllables)
        for syl in range(syllables):
            a = s_idx + syl * syl_len
            b = min(e_idx, a + int(syl_len * 0.84))
            if b <= a:
                continue
            seed = (w_idx * 17 + syl * 31 + ord(w["text"][0])) % 5
            f0 = base_f0 * (0.94 + 0.04 * seed)
            f1 = 480.0 + 95.0 * seed
            f2 = 1350.0 + 180.0 * ((seed + 2) % 5)
            length = b - a
            for i in range(length):
                t = (a + i) / sample_rate
                env = math.sin(math.pi * i / length) ** 0.75
                # Harmonic voiced carrier + two speech formants.
                val = (
                    0.46 * math.sin(2.0 * math.pi * f0 * t)
                    + 0.28 * math.sin(2.0 * math.pi * (2.0 * f0) * t)
                    + 0.16 * math.sin(2.0 * math.pi * f1 * t)
                    + 0.10 * math.sin(2.0 * math.pi * f2 * t)
                )
                sample_val = int(max(-30000, min(30000, val * env * 14500.0)))
                samples[a + i] = sample_val

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return total_ms, timed


def synthesize_avatar_audio(
    *,
    script: str,
    voice: str,
    speed: float,
    out_wav: Path,
    settings: Settings | None = None,
    tenant_id: uuid.UUID | None = None,
) -> tuple[int, list[dict[str, Any]], str]:
    """Synthesize narration WAV for an avatar scene. Reuses Voicebox when `voicebox:` profile is selected."""
    if voice.startswith(voicebox.PREFIX) and settings is not None and tenant_id is not None:
        tts = voicebox.tts_for_job(settings, tenant_id, voice, speed)
        tts.synthesize(script, out_wav)
        with wave.open(str(out_wav), "rb") as wf:
            duration_ms = round(wf.getnframes() / max(1, wf.getframerate()) * 1000)
        timed = _split_words_with_timing(script, duration_ms)
        return duration_ms, timed, "voicebox"

    duration_ms, timed = _synthesize_formant_wav(script, voice, speed, out_wav)
    return duration_ms, timed, "native_formant_tts"


def extract_viseme_track(wav_path: Path, fps: int) -> list[dict[str, float]]:
    """Extract frame-by-frame lip-sync openness & width features directly from the narration WAV."""
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    if sampwidth != 2:
        raise AvatarError(f"unsupported WAV sample width: {sampwidth}")
    total_samples = len(raw) // 2
    pcm = struct.unpack(f"<{total_samples}h", raw)
    if channels > 1:
        pcm = pcm[::channels]
    samples_per_video_frame = max(1, int(round(sr / max(1, fps))))
    total_video_frames = max(1, math.ceil(len(pcm) / samples_per_video_frame))
    track: list[dict[str, float]] = []
    for f in range(total_video_frames):
        chunk = pcm[f * samples_per_video_frame : (f + 1) * samples_per_video_frame]
        if not chunk:
            track.append({"openness": 0.0, "width": 0.5, "energy": 0.0})
            continue
        rms = math.sqrt(sum(s * s for s in chunk) / len(chunk)) / 32768.0
        zcr = sum(1 for a, b in zip(chunk, chunk[1:], strict=False) if (a < 0 <= b) or (b < 0 <= a)) / max(
            1, len(chunk) - 1
        )
        # Smooth perceptual mapping into mouth openness (0..1) and horizontal spread (0.35..1.0).
        openness = min(1.0, max(0.0, (rms - 0.015) / 0.24))
        width = min(1.0, max(0.35, 0.55 + (0.35 if zcr > 0.06 else -0.15) * openness))
        track.append({"openness": openness, "width": width, "energy": rms})
    # Light temporal smoothing for natural mouth articulation.
    smoothed: list[dict[str, float]] = []
    for i, cur in enumerate(track):
        prev_o = track[i - 1]["openness"] if i > 0 else cur["openness"]
        next_o = track[i + 1]["openness"] if i + 1 < len(track) else cur["openness"]
        smoothed.append(
            {
                "openness": 0.25 * prev_o + 0.5 * cur["openness"] + 0.25 * next_o,
                "width": cur["width"],
                "energy": cur["energy"],
            }
        )
    return smoothed


# ---------- Native Lip-Sync Frame Renderer ----------


def _hex_rgb(code: str) -> tuple[int, int, int]:
    c = code.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


def _load_ui_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_studio_backdrop(width: int, height: int, top_hex: str, bottom_hex: str, accent_hex: str) -> Image.Image:
    top = _hex_rgb(top_hex)
    bot = _hex_rgb(bottom_hex)
    acc = _hex_rgb(accent_hex)
    img = Image.new("RGB", (width, height), top)
    draw = ImageDraw.Draw(img)
    steps = max(1, height // 6)
    for step in range(steps):
        t = step / max(1, steps - 1)
        color = tuple(int(top[c] * (1 - t) + bot[c] * t) for c in range(3))
        y0 = int(step * height / steps)
        y1 = int((step + 1) * height / steps) + 1
        draw.rectangle([0, y0, width, y1], fill=color)
    # Soft studio key-light halo behind presenter.
    halo = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    cx, cy = width // 2, int(height * 0.42)
    for r_mult, alpha in ((0.44, 18), (0.34, 24), (0.24, 30)):
        r = int(min(width, height) * r_mult)
        hd.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(acc[0], acc[1], acc[2], alpha))
    return Image.alpha_composite(img.convert("RGBA"), halo).convert("RGB")


def _draw_stock_avatar(
    draw: ImageDraw.ImageDraw,
    spec: StockAvatarSpec,
    width: int,
    height: int,
    *,
    openness: float,
    mouth_width_ratio: float,
    blink: bool,
    sway_x: float,
    bob_y: float,
) -> None:
    cx = width / 2.0 + sway_x
    cy = height * 0.41 + bob_y
    scale = min(width, height) / 1080.0
    skin = _hex_rgb(spec.skin)
    skin_shadow = _hex_rgb(spec.skin_shadow)
    hair = _hex_rgb(spec.hair)
    shirt = _hex_rgb(spec.shirt)
    accent = _hex_rgb(spec.accent)

    # Shoulders & torso
    sh_w = 340 * scale
    sh_y = cy + 200 * scale
    draw.rounded_rectangle(
        [cx - sh_w, sh_y, cx + sh_w, height * 0.88],
        radius=int(140 * scale),
        fill=shirt,
        outline=accent,
        width=max(2, int(4 * scale)),
    )
    # Collar accent
    draw.polygon(
        [
            (cx - 80 * scale, sh_y),
            (cx, sh_y + 110 * scale),
            (cx + 80 * scale, sh_y),
        ],
        fill=(245, 247, 250),
    )
    # Neck
    draw.rounded_rectangle(
        [cx - 56 * scale, cy + 125 * scale, cx + 56 * scale, sh_y + 35 * scale],
        radius=int(24 * scale),
        fill=skin_shadow,
    )
    # Back hair for long/bob styles
    head_rx, head_ry = 165 * scale, 205 * scale
    if spec.hair_style in ("long", "bob"):
        hair_bottom = cy + (260 if spec.hair_style == "long" else 170) * scale
        draw.rounded_rectangle(
            [cx - head_rx * 1.18, cy - head_ry * 0.85, cx + head_rx * 1.18, hair_bottom],
            radius=int(95 * scale),
            fill=hair,
        )
    # Ears
    for side in (-1, 1):
        ex = cx + side * (head_rx - 4 * scale)
        draw.ellipse([ex - 26 * scale, cy - 22 * scale, ex + 26 * scale, cy + 44 * scale], fill=skin_shadow)
    # Head oval
    draw.ellipse([cx - head_rx, cy - head_ry, cx + head_rx, cy + head_ry], fill=skin)
    # Top hair crown
    draw.pieslice(
        [cx - head_rx * 1.06, cy - head_ry * 1.12, cx + head_rx * 1.06, cy + head_ry * 0.12],
        start=180,
        end=360,
        fill=hair,
    )
    # Eyebrows (subtle lift with vocal energy)
    brow_lift = openness * 8 * scale
    for side in (-1, 1):
        bx = cx + side * 60 * scale
        by = cy - 62 * scale - brow_lift
        draw.line([(bx - 30 * scale, by), (bx + 30 * scale, by - 4 * scale)], fill=hair, width=max(4, int(9 * scale)))
    # Eyes (blink smoothly)
    eye_y = cy - 24 * scale
    for side in (-1, 1):
        ex = cx + side * 60 * scale
        if blink:
            draw.line(
                [(ex - 24 * scale, eye_y), (ex + 24 * scale, eye_y)], fill=(35, 30, 30), width=max(3, int(6 * scale))
            )
        else:
            draw.ellipse(
                [ex - 24 * scale, eye_y - 16 * scale, ex + 24 * scale, eye_y + 16 * scale], fill=(252, 252, 252)
            )
            draw.ellipse([ex - 12 * scale, eye_y - 12 * scale, ex + 12 * scale, eye_y + 12 * scale], fill=(38, 30, 26))
            draw.ellipse([ex - 4 * scale, eye_y - 7 * scale, ex + 3 * scale, eye_y], fill=(255, 255, 255))
        if spec.glasses:
            draw.rounded_rectangle(
                [ex - 42 * scale, eye_y - 28 * scale, ex + 42 * scale, eye_y + 28 * scale],
                radius=int(12 * scale),
                outline=(230, 236, 245),
                width=max(3, int(5 * scale)),
            )
    if spec.glasses:
        draw.line(
            [(cx - 18 * scale, eye_y), (cx + 18 * scale, eye_y)], fill=(230, 236, 245), width=max(3, int(5 * scale))
        )
    # Nose
    draw.line(
        [(cx, cy - 6 * scale), (cx - 10 * scale, cy + 44 * scale), (cx + 12 * scale, cy + 48 * scale)],
        fill=skin_shadow,
        width=max(3, int(6 * scale)),
    )
    # Audio-driven lip-sync mouth viseme
    mouth_y = cy + 102 * scale
    mw = (42 + 28 * mouth_width_ratio) * scale
    mh = (6 + 44 * openness) * scale
    if openness < 0.08:
        draw.arc(
            [cx - mw, mouth_y - 14 * scale, cx + mw, mouth_y + 16 * scale],
            start=15,
            end=165,
            fill=(150, 62, 62),
            width=max(4, int(8 * scale)),
        )
    else:
        draw.ellipse(
            [cx - mw, mouth_y - mh * 0.55, cx + mw, mouth_y + mh * 0.75],
            fill=(74, 24, 30),
            outline=(176, 76, 76),
            width=max(3, int(6 * scale)),
        )
        # Upper teeth strip when mouth opens
        if openness > 0.25:
            draw.rounded_rectangle(
                [cx - mw * 0.65, mouth_y - mh * 0.42, cx + mw * 0.65, mouth_y - mh * 0.12],
                radius=int(4 * scale),
                fill=(248, 248, 248),
            )
        # Tongue hint on wide vowels
        if openness > 0.55:
            draw.ellipse(
                [cx - mw * 0.45, mouth_y + mh * 0.15, cx + mw * 0.45, mouth_y + mh * 0.65],
                fill=(185, 84, 88),
            )


def _draw_custom_avatar_frame(
    frame: Image.Image,
    portrait: Image.Image,
    *,
    accent_hex: str,
    openness: float,
    mouth_width_ratio: float,
    bob_y: float,
) -> None:
    width, height = frame.size
    size = int(min(width, height) * 0.62)
    resized = portrait.resize((size, size), Image.Resampling.LANCZOS)
    x0 = (width - size) // 2
    y0 = int(height * 0.16 + bob_y)
    # Circular portrait mask with accent ring
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, size, size], fill=255)
    frame.paste(resized, (x0, y0), mask)
    draw = ImageDraw.Draw(frame)
    acc = _hex_rgb(accent_hex)
    draw.ellipse([x0 - 6, y0 - 6, x0 + size + 6, y0 + size + 6], outline=acc, width=8)
    # Audio-driven lip-sync equalizer/mouth pulse indicator on lower edge of custom portrait
    bar_cy = y0 + int(size * 0.84)
    mw = int(size * (0.14 + 0.10 * mouth_width_ratio))
    mh = int(size * (0.018 + 0.065 * openness))
    draw.rounded_rectangle(
        [width // 2 - mw, bar_cy - mh // 2, width // 2 + mw, bar_cy + max(6, mh // 2)],
        radius=max(4, mh // 2),
        fill=(acc[0], acc[1], acc[2]),
    )


def _active_caption_window(words: list[dict[str, Any]], now_ms: int, window: int = 5) -> str:
    if not words:
        return ""
    idx = 0
    for i, w in enumerate(words):
        if w["start_ms"] <= now_ms:
            idx = i
        else:
            break
    chunk_start = (idx // window) * window
    return " ".join(w["text"] for w in words[chunk_start : chunk_start + window])


def _write_srt(words: list[dict[str, Any]], out_path: Path, chunk_size: int = 6) -> None:
    def _ts(ms: int) -> str:
        s, rem_ms = divmod(max(0, ms), 1000)
        h, rem_s = divmod(s, 3600)
        m, sec = divmod(rem_s, 60)
        return f"{h:02d}:{m:02d}:{sec:02d},{rem_ms:03d}"

    lines: list[str] = []
    for idx in range(0, len(words), chunk_size):
        chunk = words[idx : idx + chunk_size]
        if not chunk:
            continue
        seq = idx // chunk_size + 1
        lines.append(str(seq))
        lines.append(f"{_ts(chunk[0]['start_ms'])} --> {_ts(chunk[-1]['end_ms'])}")
        lines.append(" ".join(w["text"] for w in chunk))
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def _ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise AvatarError("ffmpeg is not installed")
    return found


def _ffprobe_bin() -> str:
    found = shutil.which("ffprobe")
    if not found:
        raise AvatarError("ffprobe is not installed")
    return found


def probe_avatar_mp4(path: Path) -> dict[str, Any]:
    """Run ffprobe via run_bounded and extract stream, duration, and AI-disclosure container tags."""
    proc = run_bounded(
        [
            _ffprobe_bin(),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=60.0,
        text=True,
    )
    if proc.returncode != 0:
        raise AvatarError(f"ffprobe failed for {path.name}: {proc.stderr.strip()}")
    info = json.loads(proc.stdout or "{}")
    video = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    audio = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if len(video) != 1 or len(audio) != 1:
        raise AvatarError(f"expected 1 video + 1 audio stream, got {len(video)} + {len(audio)}")
    v, a = video[0], audio[0]
    fmt = info.get("format", {})
    tags = {str(k).lower(): str(v_) for k, v_ in (fmt.get("tags") or {}).items()}
    return {
        "width": int(v["width"]),
        "height": int(v["height"]),
        "video_codec": str(v.get("codec_name", "")),
        "pix_fmt": str(v.get("pix_fmt", "")),
        "audio_codec": str(a.get("codec_name", "")),
        "audio_sample_rate": int(a.get("sample_rate") or 0),
        "duration_ms": round(float(fmt.get("duration") or 0.0) * 1000),
        "size_bytes": path.stat().st_size,
        "format_tags": tags,
    }


def _metadata_ffmpeg_args(
    *,
    title: str,
    disclosure: dict[str, Any],
    provenance_sha256: str,
) -> list[str]:
    """Build FFmpeg MP4 container metadata flags embedding mandatory AI-generated disclosure."""
    return [
        "-movflags",
        "+faststart+use_metadata_tags",
        "-metadata",
        f"title={title}",
        "-metadata",
        f"comment={AI_DISCLOSURE_STATEMENT}",
        "-metadata",
        f"description={AI_DISCLOSURE_STATEMENT}",
        "-metadata",
        "ai_generated=true",
        "-metadata",
        f"ai_disclosure={disclosure['label']}",
        "-metadata",
        f"avatar_id={disclosure['avatar_id']}",
        "-metadata",
        f"avatar_kind={disclosure['avatar_kind']}",
        "-metadata",
        f"lipsync_provider={disclosure['lipsync_provider']}",
        "-metadata",
        f"lipsync_license={disclosure['lipsync_license']}",
        "-metadata",
        "commercial_output_allowed=true",
        "-metadata",
        f"watermark_text={disclosure['watermark_text']}",
        "-metadata",
        f"provenance_sha256={provenance_sha256}",
    ]


def _render_via_external_provider(
    *,
    provider: LipSyncProviderSpec,
    conn: AvatarProviderConnection,
    settings: Settings,
    portrait_png: bytes,
    audio_wav: bytes,
    script: str,
    width: int,
    height: int,
    fps: int,
    raw_out: Path,
) -> None:
    """Call a tenant-configured commercial lip-sync HTTP API (mocked in tests; SSRF-checked for live calls)."""
    api_key = open_(settings.signing_secret, conn.tenant_id, conn.api_key_sealed) if conn.api_key_sealed else None
    headers = {"Accept": "application/json, video/mp4"}
    if api_key:
        if provider.id == "heygen_api":
            headers["X-Api-Key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"

    if _test_lipsync_transport is None:
        parts = urlsplit(conn.base_url)
        netguard.public_addresses(parts.hostname or "", parts.port or 443)

    endpoint = (
        f"{conn.base_url.rstrip('/')}/v2/video/lipsync"
        if provider.id == "heygen_api"
        else f"{conn.base_url.rstrip('/')}/lipsync"
    )
    payload = {
        "provider": provider.id,
        "script": script,
        "width": width,
        "height": height,
        "fps": fps,
        "portrait_base64": base64.b64encode(portrait_png).decode("ascii"),
        "audio_base64": base64.b64encode(audio_wav).decode("ascii"),
    }
    with httpx.Client(
        timeout=httpx.Timeout(120.0, connect=10.0),
        follow_redirects=False,
        transport=_test_lipsync_transport,
        trust_env=False,
    ) as client:
        resp = client.post(endpoint, json=payload, headers=headers)
    if resp.status_code >= 400:
        raise AvatarError(f"external lip-sync provider {provider.id} returned HTTP {resp.status_code}")
    ctype = (resp.headers.get("content-type") or "").lower()
    if "video/" in ctype or resp.content[:8].endswith(b"ftyp"):
        raw_out.write_bytes(resp.content)
        return
    try:
        body = resp.json()
        video_b64 = body.get("video_base64")
        if isinstance(video_b64, str) and video_b64:
            raw_out.write_bytes(base64.b64decode(video_b64))
            return
    except Exception as exc:
        raise AvatarError(f"external lip-sync provider {provider.id} returned unreadable payload") from exc
    raise AvatarError(f"external lip-sync provider {provider.id} response had no video bytes")


def _wrap_external_video_with_disclosure(
    *,
    raw_in: Path,
    audio_wav: Path,
    out_mp4: Path,
    width: int,
    height: int,
    fps: int,
    title: str,
    watermark_text: str,
    disclosure: dict[str, Any],
    provenance_sha256: str,
    preview_png: Path,
) -> None:
    """Ensure even external-provider avatar videos carry visual watermark + MP4 AI-generated metadata tags."""
    # Render a clean transparent RGBA watermark overlay via Pillow so we never depend on ffmpeg drawtext/freetype.
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    badge_font = _load_ui_font(max(18, int(width * 0.022)))
    tw = od.textlength(watermark_text, font=badge_font)
    pad_x, pad_y = 20, 10
    bx1 = width - int(width * 0.05)
    bx0 = max(20, int(bx1 - tw - 2 * pad_x))
    by0 = int(height * 0.05)
    by1 = by0 + int(width * 0.026) + 2 * pad_y
    od.rounded_rectangle([bx0, by0, bx1, by1], radius=14, fill=(15, 23, 42, 195), outline=(56, 189, 248, 220), width=2)
    od.text((bx0 + pad_x, by0 + pad_y), watermark_text, font=badge_font, fill=(248, 250, 252, 255))
    wm_path = out_mp4.with_name("watermark_overlay.png")
    overlay.save(wm_path, format="PNG")
    try:
        tmp = out_mp4.with_suffix(".partial.mp4")
        cmd = [
            _ffmpeg_bin(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(raw_in),
            "-i",
            str(wm_path),
            "-i",
            str(audio_wav),
            "-filter_complex",
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={fps},format=rgba[base];"
            f"[base][1:v]overlay=0:0:format=auto,format=yuv420p[v]",
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ar",
            "44100",
            "-ac",
            "1",
            "-shortest",
            *_metadata_ffmpeg_args(title=title, disclosure=disclosure, provenance_sha256=provenance_sha256),
            str(tmp),
        ]
        proc = run_bounded(cmd, timeout=180.0, text=True)
        if proc.returncode != 0:
            raise AvatarError(f"ffmpeg disclosure wrap failed: {proc.stderr.strip()}")
        os.replace(tmp, out_mp4)
        # Extract preview frame
        pproc = run_bounded(
            [
                _ffmpeg_bin(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                "0.3",
                "-i",
                str(out_mp4),
                "-frames:v",
                "1",
                str(preview_png),
            ],
            timeout=60.0,
            text=True,
        )
        if pproc.returncode != 0 or not preview_png.is_file():
            overlay.convert("RGB").save(preview_png, format="PNG")
    finally:
        wm_path.unlink(missing_ok=True)


def render_avatar_scene_files(
    *,
    scene: AvatarScene,
    settings: Settings,
    db: Session,
    approve_external_provider: bool = False,
) -> dict[str, Any]:
    """Render an AvatarScene to a verified H.264+AAC MP4 with lip-sync, watermark, disclosure, and provenance."""
    provider = validate_lipsync_provider(scene.lipsync_provider)
    check_public_figure_impersonation(scene.title, scene.script)
    watermark_text = validate_watermark_text(scene.watermark_text)

    # Resolve avatar (stock or tenant-owned custom avatar)
    stock_spec: StockAvatarSpec | None = None
    custom_avatar: CustomAvatar | None = None
    custom_portrait: Image.Image | None = None
    consent_sha256: str | None = None
    avatar_name: str
    avatar_license: str

    if scene.avatar_kind == "stock":
        stock_spec = get_stock_avatar(scene.avatar_id)
        avatar_name = stock_spec.name
        avatar_license = stock_spec.license
    else:
        try:
            cid = uuid.UUID(scene.avatar_id)
        except ValueError as exc:
            raise AvatarNotFoundError("custom avatar not found") from exc
        custom_avatar = db.execute(
            select(CustomAvatar).where(CustomAvatar.id == cid, CustomAvatar.tenant_id == scene.tenant_id)
        ).scalar_one_or_none()
        if custom_avatar is None:
            raise AvatarNotFoundError("custom avatar not found")
        if not isinstance(custom_avatar.consent_attestation, dict) or not custom_avatar.consent_attestation.get(
            "confirmed"
        ):
            raise AvatarValidationError("custom avatar lacks a confirmed consent attestation")
        consent_sha256 = custom_avatar.consent_attestation.get("sha256")
        avatar_name = custom_avatar.name
        avatar_license = custom_avatar.license_attestation
        portrait_path = settings.data_dir / custom_avatar.image_path
        if not portrait_path.is_file():
            raise AvatarError("custom avatar portrait image is missing on disk")
        with Image.open(portrait_path) as img:
            custom_portrait = img.convert("RGB")

    # Voice & consent verification (reusing voicebox/consent from VS-10-011)
    validate_voice_and_consent(
        scene.voice,
        scene.voice_consent_attestation,
        settings=settings,
        db=db,
        tenant_id=scene.tenant_id,
        verify_voicebox_live=scene.voice.startswith(voicebox.PREFIX),
    )
    voice_consent_sha256 = (
        hashlib.sha256(scene.voice_consent_attestation.encode("utf-8")).hexdigest()
        if scene.voice_consent_attestation
        else None
    )

    # External provider credentials + explicit approval check
    ext_conn: AvatarProviderConnection | None = None
    if provider.requires_external_credentials:
        ext_conn = db.execute(
            select(AvatarProviderConnection).where(
                AvatarProviderConnection.tenant_id == scene.tenant_id,
                AvatarProviderConnection.provider == provider.id,
            )
        ).scalar_one_or_none()
        if ext_conn is None:
            raise AvatarApprovalRequiredError(
                f"external lip-sync provider {provider.id!r} requires tenant-supplied credentials "
                f"(PUT /v1/avatars/providers/{provider.id})"
            )
        if not ext_conn.approved_for_live_calls or not approve_external_provider:
            raise AvatarApprovalRequiredError(
                f"external lip-sync provider {provider.id!r} requires explicit approval "
                "(set approved_for_live_calls=true on the provider connection and pass approve_external_provider=true)"
            )

    out_dir = scene_render_dir(settings.data_dir, scene.tenant_id, scene.id)
    audio_wav = out_dir / "narration.wav"
    out_mp4 = out_dir / "output.mp4"
    preview_png = out_dir / "preview.png"
    captions_srt = out_dir / "captions.srt"
    metadata_json = out_dir / "metadata.json"
    provenance_json = out_dir / "provenance.json"

    # 1. Synthesize narration audio
    duration_ms, timed_words, tts_engine = synthesize_avatar_audio(
        script=scene.script,
        voice=scene.voice,
        speed=scene.speed,
        out_wav=audio_wav,
        settings=settings,
        tenant_id=scene.tenant_id,
    )
    audio_bytes = audio_wav.read_bytes()
    audio_sha256 = hashlib.sha256(audio_bytes).hexdigest()
    script_sha256 = hashlib.sha256(scene.script.encode("utf-8")).hexdigest()
    _write_srt(timed_words, captions_srt)

    # Pre-output disclosure & preliminary provenance digest (bound to output_sha256 right after encode)
    prelim_disclosure = build_disclosure_metadata(
        avatar_id=scene.avatar_id,
        avatar_kind=scene.avatar_kind,
        avatar_name=avatar_name,
        lipsync_provider=provider.id,
        lipsync_license=provider.license,
        voice=scene.voice,
        watermark_text=watermark_text,
        consent_recorded=bool(consent_sha256 or voice_consent_sha256),
        consent_sha256=consent_sha256,
        voice_consent_sha256=voice_consent_sha256,
    )
    prelim_prov_hash = hashlib.sha256(
        f"{scene.id}:{scene.avatar_id}:{provider.id}:{script_sha256}:{audio_sha256}".encode()
    ).hexdigest()

    width, height, fps = int(scene.width), int(scene.height), int(scene.fps)

    # 2. Render video via external commercial provider OR local native viseme lip-sync engine
    if provider.requires_external_credentials and ext_conn is not None:
        # Prepare a reference portrait PNG
        if custom_portrait is not None:
            pbuf = io.BytesIO()
            custom_portrait.save(pbuf, format="PNG")
            portrait_png_bytes = pbuf.getvalue()
        else:
            assert stock_spec is not None
            still = _make_studio_backdrop(720, 720, stock_spec.bg_top, stock_spec.bg_bottom, stock_spec.accent)
            _draw_stock_avatar(
                ImageDraw.Draw(still),
                stock_spec,
                720,
                720,
                openness=0.1,
                mouth_width_ratio=0.5,
                blink=False,
                sway_x=0.0,
                bob_y=0.0,
            )
            pbuf = io.BytesIO()
            still.save(pbuf, format="PNG")
            portrait_png_bytes = pbuf.getvalue()
        raw_ext_mp4 = out_dir / "external_raw.mp4"
        try:
            _render_via_external_provider(
                provider=provider,
                conn=ext_conn,
                settings=settings,
                portrait_png=portrait_png_bytes,
                audio_wav=audio_bytes,
                script=scene.script,
                width=width,
                height=height,
                fps=fps,
                raw_out=raw_ext_mp4,
            )
            _wrap_external_video_with_disclosure(
                raw_in=raw_ext_mp4,
                audio_wav=audio_wav,
                out_mp4=out_mp4,
                width=width,
                height=height,
                fps=fps,
                title=scene.title,
                watermark_text=watermark_text,
                disclosure=prelim_disclosure,
                provenance_sha256=prelim_prov_hash,
                preview_png=preview_png,
            )
        finally:
            raw_ext_mp4.unlink(missing_ok=True)
    else:
        visemes = extract_viseme_track(audio_wav, fps)
        bg_top = stock_spec.bg_top if stock_spec is not None else scene.background_color
        bg_bot = stock_spec.bg_bottom if stock_spec is not None else "#0B1120"
        accent_hex = stock_spec.accent if stock_spec is not None else "#38BDF8"
        backdrop = _make_studio_backdrop(width, height, bg_top, bg_bot, accent_hex)

        caption_font = _load_ui_font(max(28, int(width * 0.044)))
        name_font = _load_ui_font(max(22, int(width * 0.030)))
        role_font = _load_ui_font(max(18, int(width * 0.022)))
        badge_font = _load_ui_font(max(18, int(width * 0.021)))

        frames_dir = out_dir / "_frames"
        if frames_dir.exists():
            shutil.rmtree(frames_dir)
        frames_dir.mkdir(parents=True, exist_ok=True)
        try:
            # Render at half scale when >= 1080p for fast crisp PIL drawing, then scale smoothly in FFmpeg?
            # No: draw directly at native resolution (1080x1920) or 540x960 upscaled — let's draw at
            # exact target width x height so text & edges are razor sharp, using rawvideo pipe to FFmpeg!
            raw_frames_buf = bytearray()
            # Keep memory bounded: write frames into an uncompressed RGB24 stream file fed directly to ffmpeg.
            raw_video_path = out_dir / "_video.rgb"
            preview_idx = min(len(visemes) - 1, max(0, len(visemes) // 3))
            with raw_video_path.open("wb") as rvf:
                for f_idx, vis in enumerate(visemes):
                    now_ms = int(round(f_idx * 1000.0 / max(1, fps)))
                    frame = backdrop.copy()
                    blink = (f_idx % max(1, fps * 3)) in (fps * 3 - 2, fps * 3 - 1)
                    sway_x = math.sin(f_idx * 0.06) * (width * 0.006)
                    bob_y = math.cos(f_idx * 0.09) * (height * 0.004)

                    if stock_spec is not None:
                        _draw_stock_avatar(
                            ImageDraw.Draw(frame),
                            stock_spec,
                            width,
                            height,
                            openness=vis["openness"],
                            mouth_width_ratio=vis["width"],
                            blink=blink,
                            sway_x=sway_x,
                            bob_y=bob_y,
                        )
                    elif custom_portrait is not None:
                        _draw_custom_avatar_frame(
                            frame,
                            custom_portrait,
                            accent_hex=accent_hex,
                            openness=vis["openness"],
                            mouth_width_ratio=vis["width"],
                            bob_y=bob_y,
                        )

                    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
                    od = ImageDraw.Draw(overlay)

                    # Mandatory AI-generated disclosure pill badge in top-right safe zone
                    tw = od.textlength(watermark_text, font=badge_font)
                    pad_x, pad_y = int(width * 0.02), int(height * 0.007)
                    bx1 = width - int(width * 0.05)
                    bx0 = max(20, int(bx1 - tw - 2 * pad_x))
                    by0 = int(height * 0.055)
                    by1 = by0 + int(width * 0.028) + 2 * pad_y
                    od.rounded_rectangle(
                        [bx0, by0, bx1, by1],
                        radius=16,
                        fill=(15, 23, 42, 200),
                        outline=(*_hex_rgb(accent_hex), 220),
                        width=2,
                    )
                    od.text((bx0 + pad_x, by0 + pad_y), watermark_text, font=badge_font, fill=(248, 250, 252, 255))

                    # Lower-third presenter nameplate
                    np_x0, np_y0 = int(width * 0.06), int(height * 0.65)
                    np_x1, np_y1 = int(width * 0.62), int(height * 0.72)
                    od.rounded_rectangle([np_x0, np_y0, np_x1, np_y1], radius=18, fill=(15, 23, 42, 185))
                    od.rectangle([np_x0, np_y0 + 12, np_x0 + 8, np_y1 - 12], fill=(*_hex_rgb(accent_hex), 255))
                    od.text((np_x0 + 24, np_y0 + 14), avatar_name, font=name_font, fill=(255, 255, 255, 255))
                    role_label = stock_spec.role if stock_spec is not None else "Custom Consented Presenter"
                    od.text(
                        (np_x0 + 24, np_y0 + int(height * 0.032)), role_label, font=role_font, fill=(203, 213, 225, 255)
                    )

                    # Word-timed captions in lower safe zone
                    cap_text = _active_caption_window(timed_words, now_ms)
                    if cap_text:
                        cw = od.textlength(cap_text, font=caption_font)
                        cx0 = max(int(width * 0.06), int((width - cw) / 2) - 26)
                        cx1 = min(width - int(width * 0.06), int((width + cw) / 2) + 26)
                        cy0 = int(height * 0.77)
                        cy1 = cy0 + int(width * 0.06) + 32
                        od.rounded_rectangle([cx0, cy0, cx1, cy1], radius=20, fill=(0, 0, 0, 190))
                        od.text((cx0 + 26, cy0 + 16), cap_text, font=caption_font, fill=(255, 255, 255, 255))

                    composed = Image.alpha_composite(frame.convert("RGBA"), overlay).convert("RGB")
                    if f_idx == preview_idx:
                        composed.save(preview_png, format="PNG")
                    rvf.write(composed.tobytes())

            del raw_frames_buf
            tmp_mp4 = out_mp4.with_suffix(".partial.mp4")
            cmd = [
                _ffmpeg_bin(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{width}x{height}",
                "-r",
                str(fps),
                "-i",
                str(raw_video_path),
                "-i",
                str(audio_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-t",
                f"{duration_ms / 1000.0:.3f}",
                *_metadata_ffmpeg_args(
                    title=scene.title,
                    disclosure=prelim_disclosure,
                    provenance_sha256=prelim_prov_hash,
                ),
                str(tmp_mp4),
            ]
            proc = run_bounded(cmd, timeout=180.0, text=True)
            if proc.returncode != 0:
                raise AvatarError(f"ffmpeg avatar render failed: {proc.stderr.strip()}")
            os.replace(tmp_mp4, out_mp4)
        finally:
            if frames_dir.exists():
                shutil.rmtree(frames_dir, ignore_errors=True)
            (out_dir / "_video.rgb").unlink(missing_ok=True)

    # 3. Verify output MP4 via ffprobe
    probe_info = probe_avatar_mp4(out_mp4)
    if (probe_info["width"], probe_info["height"]) != (width, height):
        raise AvatarError(
            f"rendered avatar resolution {probe_info['width']}x{probe_info['height']} != expected {width}x{height}"
        )
    if probe_info["video_codec"] != "h264" or probe_info["pix_fmt"] != "yuv420p":
        raise AvatarError(f"unexpected video stream: {probe_info['video_codec']}/{probe_info['pix_fmt']}")
    if probe_info["audio_codec"] != "aac":
        raise AvatarError(f"unexpected audio codec: {probe_info['audio_codec']}")
    if abs(probe_info["duration_ms"] - duration_ms) > 150:
        raise AvatarError(
            f"rendered duration {probe_info['duration_ms']}ms differs from audio {duration_ms}ms by >150ms"
        )
    tags = probe_info["format_tags"]
    if tags.get("ai_generated") != "true" and "ai-generated" not in tags.get("comment", "").lower():
        raise AvatarError("rendered MP4 is missing required AI-generated disclosure metadata tag")

    output_sha256 = hashlib.sha256(out_mp4.read_bytes()).hexdigest()
    disclosure = build_disclosure_metadata(
        avatar_id=scene.avatar_id,
        avatar_kind=scene.avatar_kind,
        avatar_name=avatar_name,
        lipsync_provider=provider.id,
        lipsync_license=provider.license,
        voice=scene.voice,
        watermark_text=watermark_text,
        consent_recorded=bool(consent_sha256 or voice_consent_sha256),
        consent_sha256=consent_sha256,
        voice_consent_sha256=voice_consent_sha256,
        output_sha256=output_sha256,
    )
    provenance = build_provenance_record(
        scene_id=scene.id,
        tenant_id=scene.tenant_id,
        avatar_id=scene.avatar_id,
        avatar_kind=scene.avatar_kind,
        avatar_license=avatar_license,
        lipsync_provider=provider.id,
        lipsync_license=provider.license,
        script_sha256=script_sha256,
        audio_sha256=audio_sha256,
        output_sha256=output_sha256,
        watermark_text=watermark_text,
        consent_sha256=consent_sha256,
        voice_consent_sha256=voice_consent_sha256,
    )
    provenance["tts_engine"] = tts_engine
    provenance["container_tags_verified"] = True

    meta_payload = {
        "title": scene.title,
        "description": f"{scene.script.strip()}\n\n{AI_DISCLOSURE_STATEMENT}",
        "hashtags": ["#AIGenerated", "#AIAvatar", "#VideoStudio"],
        "ai_generated": True,
        "ai_disclosure": disclosure,
        "provenance": provenance,
        "probe": probe_info,
    }
    metadata_json.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")
    provenance_json.write_text(json.dumps(provenance, indent=2), encoding="utf-8")

    return {
        "output_path": str(out_mp4.relative_to(settings.data_dir)),
        "output_sha256": output_sha256,
        "duration_ms": probe_info["duration_ms"],
        "disclosure": disclosure,
        "provenance": provenance,
        "probe": probe_info,
        "artifacts": sorted(ALLOWED_ARTIFACT_NAMES),
    }


def save_provider_connection(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    provider_id: str,
    base_url: str | None = None,
    api_key: str | None = None,
    clear_api_key: bool = False,
    approved_for_live_calls: bool = False,
    cost_per_minute_usd: float | None = None,
) -> AvatarProviderConnection:
    spec = validate_lipsync_provider(provider_id)
    if not spec.requires_external_credentials:
        raise AvatarValidationError(f"provider {provider_id!r} is local and needs no external connection")
    raw_url = base_url or spec.default_base_url
    if not raw_url:
        raise AvatarValidationError(f"base_url is required for provider {provider_id!r}")
    normalized_url = normalize_provider_url(raw_url)
    if cost_per_minute_usd is not None and cost_per_minute_usd < 0:
        raise AvatarValidationError("cost_per_minute_usd must be non-negative")

    conn = db.execute(
        select(AvatarProviderConnection).where(
            AvatarProviderConnection.tenant_id == tenant_id,
            AvatarProviderConnection.provider == spec.id,
        )
    ).scalar_one_or_none()
    if conn is None:
        conn = AvatarProviderConnection(
            tenant_id=tenant_id,
            provider=spec.id,
            base_url=normalized_url,
            license_name=spec.license,
            approved_for_live_calls=approved_for_live_calls,
            cost_per_minute_usd=cost_per_minute_usd,
        )
        db.add(conn)
    else:
        conn.base_url = normalized_url
        conn.license_name = spec.license
        conn.approved_for_live_calls = approved_for_live_calls
        if cost_per_minute_usd is not None:
            conn.cost_per_minute_usd = cost_per_minute_usd

    if clear_api_key:
        conn.api_key_sealed = None
    elif api_key is not None and api_key.strip():
        conn.api_key_sealed = seal(settings.signing_secret, tenant_id, api_key.strip())
    db.flush()
    return conn
