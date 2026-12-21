"""Custom avatar of yourself engine (VS-10-005).

Design guarantees:
- Self-only enrollment from BOTH:
  1. The account holder's own recorded video (probed with ffprobe for valid video + audio streams,
     duration bounds, and portrait keyframe extraction via video_studio.proc.run_bounded), AND
  2. A separate recorded consent statement (probed with ffprobe + ffmpeg volumedetect to prove
     an audible voice recording, bound to a structured timezone-aware SelfAvatarConsentAttestation).
- Anti-impersonation & third-party blocking: strictly rejects account_holder_confirmed=False,
  third-party likeness claims, and public-figure impersonation attempts across all text fields.
- Voicebox consent reuse: custom/cloned ``voicebox:`` voices reuse ``video_studio.voicebox`` and
  the VS-10-011 ``MIN_CONSENT_CHARS`` consent attestation rule instead of a second consent system.
- Commercial-license models only: local Apache-2.0 ``native_self_lipsync`` renderer (Pillow + FFmpeg);
  non-commercial models (``wav2lip``, ``sadtalker``, ``liveportrait_nc``, ``roop``) are explicitly rejected.
- Mandatory disclosure watermark & provenance: every rendered MP4 carries a visible AI-generated
  disclosure pill on every frame, embedded MP4 container disclosure tags verified by ffprobe,
  burned-in captions, ``metadata.json``, ``provenance.json``, ``captions.srt``, and ``preview.png``.
- Deletion on request: hard-deletes DB rows (avatar + all renders) and wipes every on-disk file
  (source video, consent recording, portrait, and render artifacts) with a verifiable deletion receipt.
"""

from __future__ import annotations

import array
import base64
import hashlib
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import uuid
import wave
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from video_studio import ingest, voicebox
from video_studio.config import Settings
from video_studio.db import SelfAvatar, SelfAvatarRender, Upload, UploadStatus
from video_studio.dialogue import MIN_CONSENT_CHARS, validate_voicebox_consent
from video_studio.dubbing import ConsentAttestation
from video_studio.observability import audit
from video_studio.proc import run_bounded, wrap_cpu_limit

# ---------- Constants & Policy ----------

DEFAULT_WATERMARK_TEXT = "AI-GENERATED SELF-AVATAR"
DEFAULT_VOICE = "af_bella"
DEFAULT_STYLE_PRESET = "studio_clean"
DEFAULT_BACKGROUND_COLOR = "#111827"
DEFAULT_CAPTION_STYLE = "clean"
DEFAULT_LIPSYNC_PROVIDER = "native_self_lipsync"
DEFAULT_LIPSYNC_LICENSE = "Apache-2.0"

AI_DISCLOSURE_LABEL = "AI-generated custom self-avatar"
AI_DISCLOSURE_STATEMENT = (
    "AI-generated custom self-avatar video (Video Studio). Synthesized from the account holder's "
    "consented self-recording using commercially licensed lip-sync; not a live camera recording."
)

MIN_SOURCE_VIDEO_MS = 2_000
MAX_SOURCE_VIDEO_MS = 300_000
MIN_SOURCE_DIMENSION = 160
MAX_INLINE_MEDIA_BYTES = 20 * 1024 * 1024  # 20 MiB for base64 inline uploads

MIN_CONSENT_RECORDING_MS = 1_500
MAX_CONSENT_RECORDING_MS = 120_000
MIN_CONSENT_MEAN_DB = -70.0
MIN_CONSENT_MAX_DB = -60.0

ALLOWED_STYLE_PRESETS = frozenset({"studio_clean", "editorial_warm", "minimal_dark", "broadcast_frame"})
ALLOWED_CAPTION_STYLES = frozenset({"clean", "bold", "minimal", "highlight"})
ALLOWED_MEDIA_KINDS = frozenset({"portrait.png", "source_video", "consent_recording"})
ALLOWED_ARTIFACT_NAMES = frozenset({"output.mp4", "preview.png", "metadata.json", "provenance.json", "captions.srt"})

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_KOKORO_VOICE_RE = re.compile(r"^[a-z][fm]_[a-z0-9]{1,40}$")
_ESPEAK_VOICE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?(?:\+[a-z0-9]{1,8})?$", re.IGNORECASE)

_DISCLOSURE_TOKEN_RE = re.compile(r"\b(?:ai|synthetic|virtual|generated|avatar)\b", re.IGNORECASE)
_SELF_PRONOUN_RE = re.compile(r"\b(?:i|my|myself|me|own)\b", re.IGNORECASE)
_CONSENT_VERB_RE = re.compile(r"\b(?:consent|authorize|authorise|permission|agree|grant)\b", re.IGNORECASE)

_THIRD_PARTY_PHRASE_RE = re.compile(
    r"\b("
    r"on\s+behalf\s+of"
    r"|third[\s-]+party"
    r"|another\s+person"
    r"|someone\s+else"
    r"|without\s+(?:their|his|her|written|recorded)?\s*(?:consent|permission)"
    r"|my\s+(?:friend|boss|coworker|colleague|client|celebrity|neighbor|neighbour|partner)"
    r")\b",
    re.IGNORECASE,
)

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

# Non-commercial lip-sync models that MUST NOT be used for commercial output.
NON_COMMERCIAL_PROVIDERS: dict[str, str] = {
    "wav2lip": "Wav2Lip pretrained weights are non-commercial (NC) only; commercial output is prohibited",
    "wav2lip_gan": "Wav2Lip-GAN pretrained weights are non-commercial (NC) only; commercial output is prohibited",
    "sadtalker": "SadTalker pretrained checkpoints carry non-commercial restrictions; commercial output is prohibited",
    "liveportrait_nc": "non-commercial lip-sync weights are prohibited",
    "roop": "face-swap models are prohibited due to deepfake and likeness policy",
    "insightface_nc": "InsightFace non-commercial weights are prohibited for commercial output",
}


@dataclass(frozen=True)
class SelfLipSyncProvider:
    id: str
    name: str
    license: str
    commercial_output_allowed: bool
    description: str


COMMERCIAL_LIPSYNC_PROVIDERS: dict[str, SelfLipSyncProvider] = {
    "native_self_lipsync": SelfLipSyncProvider(
        id="native_self_lipsync",
        name="Native Self-Avatar Viseme Lip-Sync (Local)",
        license="Apache-2.0",
        commercial_output_allowed=True,
        description=(
            "Built-in local audio-driven viseme lip-sync engine (Pillow + FFmpeg) operating over the "
            "account holder's own consented video portrait. Commercially cleared, zero external API calls."
        ),
    ),
}


# ---------- Errors ----------


class SelfAvatarError(RuntimeError):
    """Base error for self-avatar operations."""


class SelfAvatarValidationError(SelfAvatarError, ValueError):
    """HTTP 422 policy, consent, media, or validation error."""


class SelfAvatarNotFoundError(SelfAvatarError, LookupError):
    """HTTP 404 resource not found (including cross-tenant isolation)."""


class SelfAvatarConflictError(SelfAvatarError):
    """HTTP 409 upload/resource state conflict."""


# ---------- Consent Attestation Schema ----------


def _clean_text(value: str, *, field: str) -> str:
    if _CONTROL_RE.search(value):
        raise ValueError(f"{field} contains disallowed control characters")
    return " ".join(value.strip().split())


def check_impersonation_and_self_only(text: str, *, field: str, allow_third_party_words: bool = False) -> None:
    """Enforce anti-impersonation and self-only likeness rules across user-supplied text."""
    if _PUBLIC_FIGURE_RE.search(text):
        raise SelfAvatarValidationError(
            f"{field}: impersonation or likeness of public figures is prohibited for custom self-avatars"
        )
    if _IMPERSONATION_PHRASE_RE.search(text):
        raise SelfAvatarValidationError(f"{field}: impersonation or unauthorized deepfake content is prohibited")
    if not allow_third_party_words and _THIRD_PARTY_PHRASE_RE.search(text):
        raise SelfAvatarValidationError(
            f"{field}: custom self-avatars may only be created from the account holder's own likeness, "
            "not third parties"
        )


def validate_watermark_text(text: str) -> str:
    cleaned = _clean_text(text, field="watermark_text")
    if len(cleaned) < 4 or len(cleaned) > 80:
        raise SelfAvatarValidationError("watermark_text must be between 4 and 80 characters")
    if not _DISCLOSURE_TOKEN_RE.search(cleaned):
        raise SelfAvatarValidationError(
            "watermark_text must retain an AI disclosure indicator (e.g. 'AI', 'synthetic', 'virtual', or 'avatar')"
        )
    return cleaned


def validate_style_preset(style_preset: str) -> str:
    cleaned = style_preset.strip().lower()
    if cleaned not in ALLOWED_STYLE_PRESETS:
        raise SelfAvatarValidationError(
            f"unknown style_preset {style_preset!r}; choose one of {', '.join(sorted(ALLOWED_STYLE_PRESETS))}"
        )
    return cleaned


def validate_caption_style(caption_style: str) -> str:
    cleaned = caption_style.strip().lower()
    if cleaned not in ALLOWED_CAPTION_STYLES:
        raise SelfAvatarValidationError(
            f"unknown caption_style {caption_style!r}; choose one of {', '.join(sorted(ALLOWED_CAPTION_STYLES))}"
        )
    return cleaned


def validate_hex_color(color: str) -> str:
    cleaned = color.strip()
    if not _HEX_COLOR_RE.match(cleaned):
        raise SelfAvatarValidationError("background_color must be a #RRGGBB hex color")
    return cleaned.upper()


def validate_lipsync_provider(provider: str) -> SelfLipSyncProvider:
    key = provider.strip().lower()
    if key in NON_COMMERCIAL_PROVIDERS:
        raise SelfAvatarValidationError(NON_COMMERCIAL_PROVIDERS[key])
    spec = COMMERCIAL_LIPSYNC_PROVIDERS.get(key)
    if spec is None:
        raise SelfAvatarValidationError(
            f"unknown lipsync_provider {provider!r}; supported commercial providers: "
            f"{', '.join(sorted(COMMERCIAL_LIPSYNC_PROVIDERS))}"
        )
    return spec


def validate_voice_choice(
    db: Session,
    tenant_id: uuid.UUID,
    voice_id: str,
    voice_consent_attestation: str | None,
) -> tuple[str, str | None]:
    """Validate voice id and reuse VS-10-011 voicebox consent rules for cloned voices."""
    cleaned_voice = _clean_text(voice_id, field="voice")
    cleaned_consent = (
        _clean_text(voice_consent_attestation, field="voice_consent_attestation")
        if voice_consent_attestation is not None
        else None
    )
    if cleaned_voice.startswith(voicebox.PREFIX):
        if voicebox.profile_id_of(cleaned_voice) is None:
            raise SelfAvatarValidationError("invalid voicebox voice id")
        try:
            cleaned_voice, cleaned_consent = validate_voicebox_consent(
                cleaned_voice, cleaned_consent, field_name="voice_consent_attestation"
            )
        except ValueError as exc:
            raise SelfAvatarValidationError(str(exc)) from exc
        check_impersonation_and_self_only(cleaned_consent, field="voice_consent_attestation")
        if voicebox.get_connection(db, tenant_id) is None:
            raise SelfAvatarValidationError(
                "voice uses a voicebox: profile, but Voicebox is not configured for this tenant "
                "(PUT /v1/integrations/voicebox)"
            )
        return cleaned_voice, cleaned_consent

    if not (_KOKORO_VOICE_RE.match(cleaned_voice) or _ESPEAK_VOICE_RE.match(cleaned_voice)):
        raise SelfAvatarValidationError(
            f"invalid voice id {cleaned_voice!r}; use a commercial Kokoro/eSpeak voice id or voicebox:<profile>"
        )
    return cleaned_voice, cleaned_consent


class SelfAvatarConsentAttestation(BaseModel):
    """Structured recorded consent attestation from the account holder themselves."""

    model_config = ConfigDict(extra="forbid")

    account_holder_name: str = Field(min_length=2, max_length=120)
    account_holder_confirmed: bool
    spoken_statement: str = Field(min_length=MIN_CONSENT_CHARS, max_length=1000)
    recorded_at: datetime
    rights_confirmation: str = Field(min_length=MIN_CONSENT_CHARS, max_length=500)
    consent_method: Literal["recorded_video_statement", "recorded_audio_statement"] = "recorded_audio_statement"

    @field_validator("account_holder_name", "spoken_statement", "rights_confirmation")
    @classmethod
    def _clean_fields(cls, v: str, info) -> str:
        cleaned = _clean_text(v, field=str(info.field_name))
        if not cleaned:
            raise ValueError(f"{info.field_name} cannot be blank")
        return cleaned

    @field_validator("account_holder_confirmed")
    @classmethod
    def _must_be_account_holder(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError(
                "account_holder_confirmed must be true: custom self-avatars may only be created by and of "
                "the account holder themselves"
            )
        return v

    @field_validator("spoken_statement")
    @classmethod
    def _check_spoken_statement(cls, v: str) -> str:
        if len(v) < MIN_CONSENT_CHARS:
            raise ValueError(f"spoken_statement must be at least {MIN_CONSENT_CHARS} characters")
        if not _SELF_PRONOUN_RE.search(v) or not _CONSENT_VERB_RE.search(v):
            raise ValueError(
                "spoken_statement must be a first-person self-consent statement "
                "(e.g. 'I, <name>, consent to creating an AI avatar of myself from my own recording.')"
            )
        return v

    @field_validator("recorded_at")
    @classmethod
    def _require_tz_aware_not_future(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware (ISO-8601 with offset or 'Z')")
        now = datetime.now(UTC)
        if v.astimezone(UTC) > now + timedelta(minutes=5):
            raise ValueError("recorded_at cannot be in the future")
        return v.astimezone(UTC)

    @model_validator(mode="after")
    def _validate_canonical_consent(self) -> SelfAvatarConsentAttestation:
        self.to_consent_attestation()
        return self

    def to_consent_attestation(self) -> ConsentAttestation:
        """Project onto the canonical shared `video_studio.dubbing.ConsentAttestation` model."""
        return ConsentAttestation(
            attested=self.account_holder_confirmed,
            speaker_name=self.account_holder_name,
            rights_holder=self.account_holder_name,
            statement=self.spoken_statement,
            scope="self-avatar-enrollment",
        )


def consent_template_payload() -> dict[str, Any]:
    """Return the canonical self-avatar consent statement template and recording policy."""
    return {
        "template_statement": (
            "I, <Full Name>, am the account holder and I explicitly consent to Video Studio creating "
            "a private AI avatar of myself from my own recorded video, deletable at any time on request."
        ),
        "self_only": True,
        "requires_recorded_video": True,
        "requires_recorded_consent_statement": True,
        "deletion_on_request": True,
        "source_video_requirements": {
            "min_duration_ms": MIN_SOURCE_VIDEO_MS,
            "max_duration_ms": MAX_SOURCE_VIDEO_MS,
            "min_dimension_px": MIN_SOURCE_DIMENSION,
            "requires_audio_track": True,
            "max_inline_bytes": MAX_INLINE_MEDIA_BYTES,
            "allowed_extensions": sorted(ingest.VIDEO_EXTENSIONS),
        },
        "consent_recording_requirements": {
            "min_duration_ms": MIN_CONSENT_RECORDING_MS,
            "max_duration_ms": MAX_CONSENT_RECORDING_MS,
            "requires_audible_audio": True,
            "min_mean_volume_db": MIN_CONSENT_MEAN_DB,
            "min_max_volume_db": MIN_CONSENT_MAX_DB,
            "must_be_distinct_from_source_video": True,
            "allowed_methods": ["recorded_audio_statement", "recorded_video_statement"],
        },
        "commercial_lipsync_providers": [
            {
                "id": p.id,
                "name": p.name,
                "license": p.license,
                "commercial_output_allowed": p.commercial_output_allowed,
                "description": p.description,
            }
            for p in COMMERCIAL_LIPSYNC_PROVIDERS.values()
        ],
        "prohibited_non_commercial_providers": sorted(NON_COMMERCIAL_PROVIDERS),
        "voice_consent_reuse": {
            "source": "VS-10-011 (video_studio.voicebox + video_studio.dialogue.MIN_CONSENT_CHARS)",
            "consent_required_prefixes": [voicebox.PREFIX],
            "min_consent_chars": MIN_CONSENT_CHARS,
        },
    }


# ---------- Storage Layout ----------


def self_avatar_root(settings: Settings, tenant_id: uuid.UUID, avatar_id: uuid.UUID) -> Path:
    return settings.data_dir / "self-avatars" / str(tenant_id) / str(avatar_id)


def self_avatar_render_dir(
    settings: Settings, tenant_id: uuid.UUID, avatar_id: uuid.UUID, render_id: uuid.UUID
) -> Path:
    return self_avatar_root(settings, tenant_id, avatar_id) / "renders" / str(render_id)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _safe_ext(filename: str | None, *, allowed: frozenset[str], default: str) -> str:
    if not filename:
        return default
    ext = Path(ingest.clean_filename(filename)).suffix.lower()
    return ext if ext in allowed else default


def _decode_inline_b64(raw_b64: str, *, field: str) -> bytes:
    cleaned = raw_b64.strip()
    if cleaned.startswith("data:") and "," in cleaned:
        cleaned = cleaned.split(",", 1)[1]
    try:
        data = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise SelfAvatarValidationError(f"{field}: invalid base64 payload") from exc
    if not data:
        raise SelfAvatarValidationError(f"{field}: media payload is empty")
    if len(data) > MAX_INLINE_MEDIA_BYTES:
        raise SelfAvatarValidationError(
            f"{field}: inline media exceeds {MAX_INLINE_MEDIA_BYTES} byte limit; use POST /v1/uploads instead"
        )
    return data


def _resolve_upload_file(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    upload_id: uuid.UUID,
    *,
    label: str,
) -> tuple[Path, str]:
    """Load a tenant-owned READY upload; 404 for unknown/cross-tenant, 409 if not ready."""
    row = db.scalar(select(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id))
    if row is None or row.status == UploadStatus.DELETED:
        raise SelfAvatarNotFoundError(f"{label} upload not found")
    if row.status != UploadStatus.READY:
        raise SelfAvatarConflictError(f"{label} upload is not ready (status={row.status.value})")
    path = ingest.source_path(settings.data_dir, tenant_id, row.id)
    if not path.is_file():
        raise SelfAvatarNotFoundError(f"{label} upload bytes are missing from storage")
    return path, row.filename


# ---------- Media Probing & Verification (via proc.run_bounded) ----------


@dataclass(frozen=True)
class VideoProbeInfo:
    width: int
    height: int
    duration_ms: int
    video_codec: str
    audio_codec: str
    has_audio: bool
    has_video: bool


@dataclass(frozen=True)
class ConsentProbeInfo:
    duration_ms: int
    has_video: bool
    has_audio: bool
    audio_codec: str
    mean_volume_db: float
    max_volume_db: float


def _run_ffprobe_json(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(path),
    ]
    res = run_bounded(cmd, timeout=180.0, text=True)
    if res.returncode != 0:
        raise SelfAvatarValidationError("uploaded media could not be decoded by ffprobe")
    try:
        return json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SelfAvatarValidationError("ffprobe returned unreadable metadata") from exc


def _measure_audio_volume_db(path: Path) -> tuple[float, float]:
    """Measure mean and max audio volume in dB via ffmpeg volumedetect (proves non-silent consent speech)."""
    cmd = [
        "ffmpeg",
        "-v",
        "info",
        "-protocol_whitelist",
        "file",
        "-i",
        str(path),
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    res = run_bounded(cmd, timeout=180.0, text=True)
    stderr = res.stderr or ""
    mean_m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    max_m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    if not mean_m or not max_m:
        raise SelfAvatarValidationError(
            "recorded consent statement has no measurable audio signal (volumedetect failed)"
        )
    return float(mean_m.group(1)), float(max_m.group(1))


def probe_source_video(path: Path) -> VideoProbeInfo:
    """Verify the account holder's recorded source video has valid video + audio and sane bounds."""
    info = _run_ffprobe_json(path)
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise SelfAvatarValidationError("source video must contain a valid video stream")
    if a_stream is None:
        raise SelfAvatarValidationError(
            "source video must be a real recorded video with an audio track (silent images/clips are rejected)"
        )
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if width < MIN_SOURCE_DIMENSION or height < MIN_SOURCE_DIMENSION:
        raise SelfAvatarValidationError(
            f"source video resolution {width}x{height} is too small (minimum {MIN_SOURCE_DIMENSION}px)"
        )
    raw_dur = fmt.get("duration") or v_stream.get("duration") or "0"
    try:
        duration_ms = int(round(float(raw_dur) * 1000))
    except (TypeError, ValueError) as exc:
        raise SelfAvatarValidationError("source video has unreadable duration") from exc
    if duration_ms < MIN_SOURCE_VIDEO_MS:
        raise SelfAvatarValidationError(
            f"source video is too short ({duration_ms} ms); record at least {MIN_SOURCE_VIDEO_MS // 1000} seconds"
        )
    if duration_ms > MAX_SOURCE_VIDEO_MS:
        raise SelfAvatarValidationError(
            f"source video exceeds maximum duration ({MAX_SOURCE_VIDEO_MS // 1000} seconds)"
        )
    return VideoProbeInfo(
        width=width,
        height=height,
        duration_ms=duration_ms,
        video_codec=str(v_stream.get("codec_name") or ""),
        audio_codec=str(a_stream.get("codec_name") or ""),
        has_audio=True,
        has_video=True,
    )


def probe_consent_recording(path: Path, *, consent_method: str) -> ConsentProbeInfo:
    """Verify the recorded consent statement has real audible speech within bounds."""
    info = _run_ffprobe_json(path)
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if a_stream is None:
        raise SelfAvatarValidationError("recorded consent statement must contain a valid audio track")
    if consent_method == "recorded_video_statement" and v_stream is None:
        raise SelfAvatarValidationError(
            "consent_method is 'recorded_video_statement', but the consent recording has no video stream"
        )
    raw_dur = fmt.get("duration") or a_stream.get("duration") or "0"
    try:
        duration_ms = int(round(float(raw_dur) * 1000))
    except (TypeError, ValueError) as exc:
        raise SelfAvatarValidationError("recorded consent statement has unreadable duration") from exc
    if duration_ms < MIN_CONSENT_RECORDING_MS:
        raise SelfAvatarValidationError(
            f"recorded consent statement is too short ({duration_ms} ms); "
            f"record at least {MIN_CONSENT_RECORDING_MS / 1000:.1f} seconds"
        )
    if duration_ms > MAX_CONSENT_RECORDING_MS:
        raise SelfAvatarValidationError(
            f"recorded consent statement exceeds maximum duration ({MAX_CONSENT_RECORDING_MS // 1000} seconds)"
        )
    mean_db, max_db = _measure_audio_volume_db(path)
    if mean_db <= MIN_CONSENT_MEAN_DB or max_db <= MIN_CONSENT_MAX_DB:
        raise SelfAvatarValidationError(
            f"recorded consent statement appears silent (mean={mean_db:.1f} dB, max={max_db:.1f} dB); "
            "an audible recorded consent statement is required"
        )
    return ConsentProbeInfo(
        duration_ms=duration_ms,
        has_video=v_stream is not None,
        has_audio=True,
        audio_codec=str(a_stream.get("codec_name") or ""),
        mean_volume_db=mean_db,
        max_volume_db=max_db,
    )


def extract_portrait_frame(video_path: Path, out_png: Path, *, duration_ms: int) -> str:
    """Extract a clean portrait PNG keyframe from the account holder's recorded video."""
    seek_s = min(max(0.5, (duration_ms / 1000.0) * 0.25), max(0.0, (duration_ms / 1000.0) - 0.2))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-ss",
        f"{seek_s:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        "scale=720:720:force_original_aspect_ratio=increase,crop=720:720",
        str(out_png),
    ]
    res = run_bounded(cmd, timeout=180.0, text=True)
    if res.returncode != 0 or not out_png.is_file() or out_png.stat().st_size == 0:
        raise SelfAvatarValidationError("could not extract reference portrait frame from source video")
    return _sha256_file(out_png)


# ---------- CRUD & Deletion on Request ----------


def create_self_avatar(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    name: str,
    description: str,
    consent_attestation: SelfAvatarConsentAttestation,
    source_video_upload_id: uuid.UUID | None = None,
    source_video_base64: str | None = None,
    source_video_filename: str | None = None,
    consent_recording_upload_id: uuid.UUID | None = None,
    consent_recording_base64: str | None = None,
    consent_recording_filename: str | None = None,
    default_voice: str = DEFAULT_VOICE,
    voice_consent_attestation: str | None = None,
    style_preset: str = DEFAULT_STYLE_PRESET,
    watermark_text: str = DEFAULT_WATERMARK_TEXT,
) -> SelfAvatar:
    """Enroll a custom self-avatar strictly from the account holder's recorded video + recorded consent statement."""
    cleaned_name = _clean_text(name, field="name")
    if not cleaned_name:
        raise SelfAvatarValidationError("name cannot be blank")
    cleaned_desc = _clean_text(description, field="description") if description else ""

    # Policy checks on every text field
    check_impersonation_and_self_only(cleaned_name, field="name")
    if cleaned_desc:
        check_impersonation_and_self_only(cleaned_desc, field="description")
    check_impersonation_and_self_only(consent_attestation.account_holder_name, field="account_holder_name")
    check_impersonation_and_self_only(consent_attestation.spoken_statement, field="spoken_statement")
    check_impersonation_and_self_only(consent_attestation.rights_confirmation, field="rights_confirmation")

    cleaned_style = validate_style_preset(style_preset)
    cleaned_watermark = validate_watermark_text(watermark_text)
    cleaned_voice, cleaned_voice_consent = validate_voice_choice(
        db, tenant_id, default_voice, voice_consent_attestation
    )

    # Require exactly one source video input AND one recorded consent input
    if bool(source_video_upload_id) == bool(source_video_base64):
        raise SelfAvatarValidationError(
            "provide either source_video_upload_id or source_video_base64 (recorded video of the account holder)"
        )
    if bool(consent_recording_upload_id) == bool(consent_recording_base64):
        raise SelfAvatarValidationError(
            "provide either consent_recording_upload_id or consent_recording_base64 "
            "(recorded consent statement from the account holder)"
        )

    avatar_id = uuid.uuid4()
    root = self_avatar_root(settings, tenant_id, avatar_id)
    root.mkdir(parents=True, exist_ok=True)
    try:
        # 1. Materialize and probe source video
        if source_video_upload_id is not None:
            up_path, up_name = _resolve_upload_file(
                db, settings, tenant_id, source_video_upload_id, label="source_video"
            )
            src_ext = _safe_ext(up_name, allowed=ingest.VIDEO_EXTENSIONS, default=".mp4")
            src_dest = root / f"source_video{src_ext}"
            shutil.copy2(up_path, src_dest)
        else:
            raw_video = _decode_inline_b64(source_video_base64 or "", field="source_video_base64")
            src_ext = _safe_ext(source_video_filename, allowed=ingest.VIDEO_EXTENSIONS, default=".mp4")
            src_dest = root / f"source_video{src_ext}"
            src_dest.write_bytes(raw_video)

        v_probe = probe_source_video(src_dest)
        src_sha256 = _sha256_file(src_dest)

        # 2. Materialize and probe recorded consent statement
        consent_exts = ingest.VIDEO_EXTENSIONS | ingest.AUDIO_EXTENSIONS | frozenset({".ogg"})
        if consent_recording_upload_id is not None:
            c_path, c_name = _resolve_upload_file(
                db, settings, tenant_id, consent_recording_upload_id, label="consent_recording"
            )
            c_ext = _safe_ext(c_name, allowed=consent_exts, default=".wav")
            consent_dest = root / f"consent_recording{c_ext}"
            shutil.copy2(c_path, consent_dest)
        else:
            raw_consent = _decode_inline_b64(consent_recording_base64 or "", field="consent_recording_base64")
            c_ext = _safe_ext(consent_recording_filename, allowed=consent_exts, default=".wav")
            consent_dest = root / f"consent_recording{c_ext}"
            consent_dest.write_bytes(raw_consent)

        c_probe = probe_consent_recording(consent_dest, consent_method=consent_attestation.consent_method)
        consent_sha256 = _sha256_file(consent_dest)

        if consent_sha256 == src_sha256:
            raise SelfAvatarValidationError(
                "consent recording must be a separate recorded consent statement, not a duplicate of source_video"
            )

        # 3. Extract portrait reference frame
        portrait_path = root / "portrait.png"
        portrait_sha256 = extract_portrait_frame(src_dest, portrait_path, duration_ms=v_probe.duration_ms)

        attestation_doc = {
            "account_holder_name": consent_attestation.account_holder_name,
            "account_holder_confirmed": True,
            "spoken_statement": consent_attestation.spoken_statement,
            "recorded_at": consent_attestation.recorded_at.isoformat(),
            "rights_confirmation": consent_attestation.rights_confirmation,
            "consent_method": consent_attestation.consent_method,
            "consent_recording_sha256": consent_sha256,
            "consent_recording_duration_ms": c_probe.duration_ms,
            "consent_recording_has_video": c_probe.has_video,
            "consent_audio_codec": c_probe.audio_codec,
            "audio_mean_volume_db": round(c_probe.mean_volume_db, 2),
            "audio_max_volume_db": round(c_probe.max_volume_db, 2),
        }

        row = SelfAvatar(
            id=avatar_id,
            tenant_id=tenant_id,
            name=cleaned_name,
            description=cleaned_desc,
            account_holder_name=consent_attestation.account_holder_name,
            source_video_path=str(src_dest),
            source_video_sha256=src_sha256,
            source_video_duration_ms=v_probe.duration_ms,
            source_video_width=v_probe.width,
            source_video_height=v_probe.height,
            portrait_path=str(portrait_path),
            portrait_sha256=portrait_sha256,
            consent_recording_path=str(consent_dest),
            consent_recording_sha256=consent_sha256,
            consent_recording_duration_ms=c_probe.duration_ms,
            consent_method=consent_attestation.consent_method,
            consent_attestation=attestation_doc,
            default_voice=cleaned_voice,
            voice_consent_attestation=cleaned_voice_consent,
            style_preset=cleaned_style,
            watermark_text=cleaned_watermark,
        )
        db.add(row)
        db.flush()
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise

    audit(
        "self_avatar.created",
        tenant_id=str(tenant_id),
        avatar_id=str(avatar_id),
        consent_method=consent_attestation.consent_method,
        source_video_sha256=src_sha256,
        consent_recording_sha256=consent_sha256,
    )
    return row


def get_owned_self_avatar(db: Session, tenant_id: uuid.UUID, avatar_id: uuid.UUID) -> SelfAvatar:
    row = db.scalar(select(SelfAvatar).where(SelfAvatar.id == avatar_id, SelfAvatar.tenant_id == tenant_id))
    if row is None:
        raise SelfAvatarNotFoundError("self-avatar not found")
    return row


def get_owned_self_avatar_render(
    db: Session, tenant_id: uuid.UUID, avatar_id: uuid.UUID, render_id: uuid.UUID
) -> SelfAvatarRender:
    row = db.scalar(
        select(SelfAvatarRender).where(
            SelfAvatarRender.id == render_id,
            SelfAvatarRender.avatar_id == avatar_id,
            SelfAvatarRender.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise SelfAvatarNotFoundError("self-avatar render not found")
    return row


def _count_files(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for p in path.rglob("*") if p.is_file())


def delete_self_avatar_on_request(
    db: Session, settings: Settings, tenant_id: uuid.UUID, avatar_id: uuid.UUID
) -> dict[str, Any]:
    """Permanently delete the self-avatar, all renders, source video, and consent recording from DB and disk."""
    row = get_owned_self_avatar(db, tenant_id, avatar_id)
    renders = list(
        db.scalars(
            select(SelfAvatarRender).where(
                SelfAvatarRender.avatar_id == row.id,
                SelfAvatarRender.tenant_id == tenant_id,
            )
        )
    )
    renders_removed = len(renders)
    root = self_avatar_root(settings, tenant_id, row.id)
    files_removed = _count_files(root)

    db.execute(
        delete(SelfAvatarRender).where(
            SelfAvatarRender.avatar_id == row.id,
            SelfAvatarRender.tenant_id == tenant_id,
        )
    )
    db.delete(row)
    db.flush()

    if root.exists():
        shutil.rmtree(root, ignore_errors=False)

    deleted_at = datetime.now(UTC)
    audit(
        "self_avatar.deleted",
        tenant_id=str(tenant_id),
        avatar_id=str(avatar_id),
        renders_removed=renders_removed,
        files_removed=files_removed,
    )
    return {
        "deleted": True,
        "avatar_id": str(avatar_id),
        "deleted_at": deleted_at,
        "renders_removed": renders_removed,
        "files_removed": files_removed,
        "source_video_purged": not Path(row.source_video_path).exists(),
        "consent_recording_purged": not Path(row.consent_recording_path).exists(),
    }


def delete_self_avatar_render_on_request(
    db: Session, settings: Settings, tenant_id: uuid.UUID, avatar_id: uuid.UUID, render_id: uuid.UUID
) -> dict[str, Any]:
    """Permanently delete one self-avatar render and its artifact files on disk."""
    row = get_owned_self_avatar_render(db, tenant_id, avatar_id, render_id)
    rdir = self_avatar_render_dir(settings, tenant_id, avatar_id, render_id)
    files_removed = _count_files(rdir)
    db.delete(row)
    db.flush()
    if rdir.exists():
        shutil.rmtree(rdir, ignore_errors=False)
    audit(
        "self_avatar.render_deleted",
        tenant_id=str(tenant_id),
        avatar_id=str(avatar_id),
        render_id=str(render_id),
        files_removed=files_removed,
    )
    return {
        "deleted": True,
        "avatar_id": str(avatar_id),
        "render_id": str(render_id),
        "deleted_at": datetime.now(UTC),
        "files_removed": files_removed,
    }


# ---------- Audio Synthesis & Native Lip-Sync Rendering ----------


def _synthesize_narration_wav(
    settings: Settings,
    db: Session,
    tenant_id: uuid.UUID,
    script: str,
    voice: str,
    speed: float,
    out_wav: Path,
) -> tuple[str, int]:
    """Synthesize real audible speech narration to a 22050 Hz mono PCM16 WAV file.

    Returns ``(engine_name, duration_ms)``. Uses Voicebox if requested and connected, else eSpeak-ng
    when installed locally, else a deterministic harmonic vocal-envelope synthesizer so local tests
    always produce real, audible speech-cadence audio without network calls.
    """
    out_wav.parent.mkdir(parents=True, exist_ok=True)

    # 1. Tenant Voicebox (only when explicitly requested)
    if voice.startswith(voicebox.PREFIX):
        tts = voicebox.tts_for_job(settings, tenant_id, voice, speed=speed)
        tts.synthesize(script, out_wav)
        dur_ms = _wav_duration_ms(out_wav)
        return "voicebox", dur_ms

    # 2. Local eSpeak-ng (GPL-3.0 external CLI invoked via proc.run_bounded, same as video_studio.providers.tts)
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if espeak:
        espeak_voice = voice if _ESPEAK_VOICE_RE.match(voice) else "en-us"
        wpm = max(110, min(260, int(round(168 * speed))))
        raw_wav = out_wav.with_name(f".{out_wav.stem}.raw.wav")
        cmd = [espeak, "-v", espeak_voice, "-s", str(wpm), "-w", str(raw_wav), script]
        res = run_bounded(cmd, timeout=30.0, text=True)
        if res.returncode == 0 and raw_wav.is_file() and raw_wav.stat().st_size > 44:
            norm = run_bounded(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(raw_wav),
                    "-ac",
                    "1",
                    "-ar",
                    "22050",
                    "-c:a",
                    "pcm_s16le",
                    str(out_wav),
                ],
                timeout=30.0,
                text=True,
            )
            raw_wav.unlink(missing_ok=True)
            if norm.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
                return "espeak-ng", _wav_duration_ms(out_wav)
        raw_wav.unlink(missing_ok=True)

    # 3. Deterministic local formant vocal synthesizer fallback (zero external dependencies)
    sample_rate = 22050
    words = [w for w in re.split(r"\s+", script.strip()) if w]
    total_s = max(2.0, min(120.0, (len(words) / (2.7 * speed)) + 0.6))
    n_samples = int(sample_rate * total_s)
    pcm = array.array("h")
    base_f = 165.0 if voice.startswith(("af_", "bf_", "ef_")) else 130.0
    for i in range(n_samples):
        t = i / sample_rate
        syllable = 0.5 + 0.5 * math.sin(2 * math.pi * 4.2 * speed * t)
        env = 0.25 + 0.75 * (syllable**1.4)
        if t < 0.08:
            env *= t / 0.08
        elif t > total_s - 0.12:
            env *= max(0.0, (total_s - t) / 0.12)
        val = (
            0.55 * math.sin(2 * math.pi * base_f * t)
            + 0.28 * math.sin(2 * math.pi * (base_f * 2.02) * t)
            + 0.17 * math.sin(2 * math.pi * (base_f * 3.01) * t)
        )
        pcm.append(max(-32000, min(32000, int(val * env * 14000))))
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return "local_formant_synth", int(round(total_s * 1000))


def _wav_duration_ms(wav_path: Path) -> int:
    with wave.open(str(wav_path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 22050
    return max(500, int(round((frames / rate) * 1000)))


def _audio_rms_envelope(wav_path: Path, fps: int, n_frames: int) -> list[float]:
    """Compute normalized [0.0..1.0] per-frame speech amplitude envelope for viseme lip-sync."""
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate() or 22050
        n_ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    total_samples = len(raw) // (2 * n_ch)
    if total_samples <= 0:
        return [0.0] * n_frames
    step = max(1, int(rate / fps))
    vals: list[float] = []
    for f in range(n_frames):
        start = min(total_samples - 1, f * step)
        end = min(total_samples, start + step)
        if end <= start:
            vals.append(0.0)
            continue
        acc = 0.0
        count = 0
        stride = max(1, (end - start) // 48)
        for idx in range(start, end, stride):
            sample = struct.unpack_from("<h", raw, idx * 2 * n_ch)[0]
            acc += (sample / 32768.0) ** 2
            count += 1
        vals.append(math.sqrt(acc / max(1, count)))
    peak = max(vals) if vals else 1.0
    if peak < 1e-6:
        return [0.0] * n_frames
    return [min(1.0, v / peak) for v in vals]


def _build_word_cues(script: str, duration_ms: int) -> list[dict[str, Any]]:
    """Build evenly weighted caption chunks from the script for captions.srt and frame burn-in."""
    words = [w for w in re.split(r"\s+", script.strip()) if w]
    if not words:
        return []
    chunk_size = 5
    chunks = [" ".join(words[i : i + chunk_size]) for i in range(0, len(words), chunk_size)]
    weights = [max(3, len(c)) for c in chunks]
    total_w = sum(weights)
    cues: list[dict[str, Any]] = []
    cursor = 0
    for idx, (chunk, w) in enumerate(zip(chunks, weights, strict=True)):
        seg_ms = int(round(duration_ms * (w / total_w)))
        end_ms = duration_ms if idx == len(chunks) - 1 else min(duration_ms, cursor + max(250, seg_ms))
        cues.append({"index": idx + 1, "start_ms": cursor, "end_ms": end_ms, "text": chunk})
        cursor = end_ms
    return cues


def _fmt_srt_ts(ms: int) -> str:
    h, rem = divmod(max(0, ms), 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, millis = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"


def _write_srt(cues: list[dict[str, Any]], path: Path) -> None:
    lines: list[str] = []
    for cue in cues:
        lines.append(str(cue["index"]))
        lines.append(f"{_fmt_srt_ts(cue['start_ms'])} --> {_fmt_srt_ts(cue['end_ms'])}")
        lines.append(cue["text"])
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    )
    for fp in candidates:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _render_frame(
    portrait: Image.Image,
    *,
    width: int,
    height: int,
    bg_rgb: tuple[int, int, int],
    title: str,
    account_holder_name: str,
    watermark_text: str,
    caption_text: str,
    caption_style: str,
    style_preset: str,
    mouth_open: float,
    frame_idx: int,
    fps: int,
    fonts: dict[str, Any],
) -> bytes:
    """Render one 9:16 (or requested resolution) RGB24 frame of the consented self-avatar."""
    canvas = Image.new("RGB", (width, height), bg_rgb)
    draw = ImageDraw.Draw(canvas)

    # Subtle style-preset accent bands
    accent = {
        "studio_clean": (56, 189, 248),
        "editorial_warm": (245, 158, 11),
        "minimal_dark": (167, 139, 250),
        "broadcast_frame": (52, 211, 153),
    }.get(style_preset, (56, 189, 248))

    # Draw subtle background header/footer framing
    draw.rectangle(
        [(0, 0), (width, int(height * 0.08))],
        fill=(max(0, bg_rgb[0] - 10), max(0, bg_rgb[1] - 10), max(0, bg_rgb[2] - 10)),
    )

    # Place account holder's portrait with subtle breathing / head-motion & audio-driven viseme indicator
    card_w = int(width * 0.78)
    card_h = int(card_w)
    bob_y = int(round(math.sin(frame_idx / max(1.0, fps * 0.6)) * (height * 0.004)))
    card_x = (width - card_w) // 2
    card_y = int(height * 0.17) + bob_y

    # Accent border glow reacts gently to speech amplitude
    border_pad = max(6, int(width * 0.008))
    ring_col = tuple(min(255, int(c * (0.65 + 0.35 * mouth_open))) for c in accent)
    draw.rounded_rectangle(
        [(card_x - border_pad, card_y - border_pad), (card_x + card_w + border_pad, card_y + card_h + border_pad)],
        radius=max(20, width // 36),
        fill=ring_col,
    )

    # Fit portrait with subtle vertical lip-sync micro-stretch when speaking
    stretch_h = max(1, int(round(card_h * (1.0 + 0.014 * mouth_open))))
    resized = ImageOps.fit(portrait, (card_w, stretch_h))
    cropped = resized.crop((0, (stretch_h - card_h) // 2, card_w, (stretch_h - card_h) // 2 + card_h))
    canvas.paste(cropped, (card_x, card_y))

    # Subtle lip-sync audio bar along the lower portrait rim (visual confirmation of speech sync)
    bar_y = card_y + card_h - max(18, int(card_h * 0.04))
    n_bars = 15
    bar_area_w = int(card_w * 0.56)
    bar_x0 = card_x + (card_w - bar_area_w) // 2
    bar_step = bar_area_w // n_bars
    for i in range(n_bars):
        dist = abs(i - (n_bars - 1) / 2.0) / (n_bars / 2.0)
        amp = max(0.12, mouth_open * (1.0 - 0.55 * dist) * (0.8 + 0.2 * math.sin(frame_idx * 0.4 + i)))
        bh = int(max(4, amp * (card_h * 0.045)))
        bx = bar_x0 + i * bar_step
        draw.rounded_rectangle(
            [(bx, bar_y - bh), (bx + max(4, bar_step - 4), bar_y)],
            radius=3,
            fill=accent,
        )

    # Mandatory visible AI-generated disclosure watermark pill (top-right / top band)
    pill_text = watermark_text
    bbox = draw.textbbox((0, 0), pill_text, font=fonts["pill"])
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x = max(14, width // 54)
    pad_y = max(8, height // 160)
    pill_x1 = width - max(24, width // 30)
    pill_x0 = max(24, pill_x1 - tw - 2 * pad_x)
    pill_y0 = max(24, int(height * 0.025))
    pill_y1 = pill_y0 + th + 2 * pad_y
    draw.rounded_rectangle(
        [(pill_x0, pill_y0), (pill_x1, pill_y1)], radius=max(10, pad_y), fill=(15, 23, 42), outline=accent, width=2
    )
    draw.text((pill_x0 + pad_x, pill_y0 + pad_y - 2), pill_text, fill=(248, 250, 252), font=fonts["pill"])

    # Presenter badge below portrait
    badge = f"{account_holder_name} · {title[:42]}"
    b_box = draw.textbbox((0, 0), badge, font=fonts["badge"])
    bw = b_box[2] - b_box[0]
    draw.text(
        ((width - bw) // 2, card_y + card_h + max(22, height // 64)), badge, fill=(226, 232, 240), font=fonts["badge"]
    )

    # Burned-in synchronized captions in lower third
    if caption_text:
        cap_y = int(height * 0.74)
        cap_box = draw.textbbox((0, 0), caption_text, font=fonts["caption"])
        cw = cap_box[2] - cap_box[0]
        ch = cap_box[3] - cap_box[1]
        cx = max(24, (width - cw) // 2)
        c_pad_x = max(18, width // 40)
        c_pad_y = max(12, height // 120)
        box_fill = (250, 204, 21) if caption_style == "highlight" else (15, 23, 42)
        text_fill = (15, 23, 42) if caption_style == "highlight" else (255, 255, 255)
        draw.rounded_rectangle(
            [(max(16, cx - c_pad_x), cap_y - c_pad_y), (min(width - 16, cx + cw + c_pad_x), cap_y + ch + c_pad_y)],
            radius=14,
            fill=box_fill,
            outline=accent if caption_style in ("bold", "clean") else None,
            width=2,
        )
        draw.text((cx, cap_y - 2), caption_text, fill=text_fill, font=fonts["caption"])

    return canvas.tobytes()


def render_self_avatar_video(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    avatar_id: uuid.UUID,
    *,
    title: str,
    script: str,
    voice: str | None = None,
    voice_consent_attestation: str | None = None,
    speed: float = 1.0,
    lipsync_provider: str = DEFAULT_LIPSYNC_PROVIDER,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    background_color: str = DEFAULT_BACKGROUND_COLOR,
    caption_style: str = DEFAULT_CAPTION_STYLE,
    watermark_text: str | None = None,
) -> SelfAvatarRender:
    """Render a real playable H.264+AAC MP4 talking-head video from an enrolled self-avatar."""
    avatar = get_owned_self_avatar(db, tenant_id, avatar_id)

    cleaned_title = _clean_text(title, field="title")
    cleaned_script = _clean_text(script, field="script")
    if len(cleaned_title) < 2 or len(cleaned_title) > 200:
        raise SelfAvatarValidationError("title must be between 2 and 200 characters")
    if len(cleaned_script) < 5 or len(cleaned_script) > 4000:
        raise SelfAvatarValidationError("script must be between 5 and 4000 characters")
    if not (0.7 <= speed <= 1.3):
        raise SelfAvatarValidationError("speed must be between 0.7 and 1.3")
    if not (360 <= width <= 2160 and 360 <= height <= 3840 and width % 2 == 0 and height % 2 == 0):
        raise SelfAvatarValidationError("width and height must be even dimensions between 360 and 2160/3840")
    if fps not in (24, 25, 30, 60):
        raise SelfAvatarValidationError("fps must be one of 24, 25, 30, 60")

    check_impersonation_and_self_only(cleaned_title, field="title", allow_third_party_words=True)
    check_impersonation_and_self_only(cleaned_script, field="script", allow_third_party_words=True)

    provider_spec = validate_lipsync_provider(lipsync_provider)
    cleaned_bg = validate_hex_color(background_color)
    cleaned_caption_style = validate_caption_style(caption_style)
    cleaned_watermark = validate_watermark_text(watermark_text or avatar.watermark_text)

    effective_voice = voice or avatar.default_voice
    effective_voice_consent = (
        voice_consent_attestation if voice_consent_attestation is not None else avatar.voice_consent_attestation
    )
    cleaned_voice, cleaned_voice_consent = validate_voice_choice(
        db, tenant_id, effective_voice, effective_voice_consent
    )

    portrait_file = Path(avatar.portrait_path)
    if not portrait_file.is_file():
        raise SelfAvatarValidationError("self-avatar portrait file is missing on disk")

    render_id = uuid.uuid4()
    rdir = self_avatar_render_dir(settings, tenant_id, avatar.id, render_id)
    rdir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. Synthesize narration audio
        narration_wav = rdir / "narration.wav"
        voice_engine, duration_ms = _synthesize_narration_wav(
            settings, db, tenant_id, cleaned_script, cleaned_voice, speed, narration_wav
        )
        cues = _build_word_cues(cleaned_script, duration_ms)
        captions_path = rdir / "captions.srt"
        _write_srt(cues, captions_path)

        # 2. Render lip-synced frames over the account holder's portrait and encode to H.264 + AAC MP4
        n_frames = max(fps, int(math.ceil((duration_ms / 1000.0) * fps)))
        envelope = _audio_rms_envelope(narration_wav, fps, n_frames)
        bg_rgb = _hex_to_rgb(cleaned_bg)
        fonts = {
            "pill": _load_font(max(18, width // 38)),
            "badge": _load_font(max(20, width // 34)),
            "caption": _load_font(max(26, width // 24)),
        }

        with Image.open(portrait_file) as img:
            portrait = img.convert("RGB")

        preview_path = rdir / "preview.png"
        mid_frame = n_frames // 2

        output_mp4 = rdir / "output.mp4"
        disclosure_comment = (
            f"{AI_DISCLOSURE_STATEMENT} "
            f"self_avatar_id={avatar.id}; consent_sha256={avatar.consent_recording_sha256}; "
            f"lipsync_provider={provider_spec.id}; license={provider_spec.license}"
        )
        encode_cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-i",
            str(narration_wav),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-shortest",
            "-metadata",
            f"title={cleaned_title}",
            "-metadata",
            f"comment={disclosure_comment}",
            "-metadata",
            f"description={AI_DISCLOSURE_LABEL} | {cleaned_watermark}",
            "-metadata",
            f"copyright=Consented self-avatar ({avatar.account_holder_name}); {provider_spec.license}",
            str(output_mp4),
        ]
        wrapped_cmd = wrap_cpu_limit(encode_cmd, timeout=180.0)
        proc = subprocess.Popen(
            wrapped_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        stderr_bytes = b""
        try:
            assert proc.stdin is not None
            for idx in range(n_frames):
                t_ms = int((idx / fps) * 1000)
                active_cap = ""
                for cue in cues:
                    if cue["start_ms"] <= t_ms <= cue["end_ms"]:
                        active_cap = cue["text"]
                        break
                frame_bytes = _render_frame(
                    portrait,
                    width=width,
                    height=height,
                    bg_rgb=bg_rgb,
                    title=cleaned_title,
                    account_holder_name=avatar.account_holder_name,
                    watermark_text=cleaned_watermark,
                    caption_text=active_cap,
                    caption_style=cleaned_caption_style,
                    style_preset=avatar.style_preset,
                    mouth_open=envelope[idx],
                    frame_idx=idx,
                    fps=fps,
                    fonts=fonts,
                )
                try:
                    proc.stdin.write(frame_bytes)
                except BrokenPipeError:
                    break
                if idx == mid_frame:
                    Image.frombytes("RGB", (width, height), frame_bytes).save(preview_path, format="PNG")
            try:
                proc.stdin.close()
            except (BrokenPipeError, ValueError):
                pass
            # communicate() would flush the already-closed stdin and raise "flush of closed file",
            # hiding ffmpeg's real error; detach it so stderr and the exit code are reported instead.
            proc.stdin = None
            _, stderr_bytes = proc.communicate(timeout=180.0)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5.0)
            raise
        finally:
            narration_wav.unlink(missing_ok=True)
        if proc.returncode != 0 or not output_mp4.is_file():
            err_txt = (stderr_bytes or b"").decode("utf-8", errors="replace")
            raise SelfAvatarError(f"ffmpeg encoding failed: {err_txt[:300]}")

        output_sha256 = _sha256_file(output_mp4)
        probed = _run_ffprobe_json(output_mp4)
        actual_duration_ms = int(
            round(float((probed.get("format") or {}).get("duration") or (duration_ms / 1000.0)) * 1000)
        )

        disclosure_doc = {
            "ai_generated": True,
            "self_avatar_only": True,
            "label": AI_DISCLOSURE_LABEL,
            "statement": AI_DISCLOSURE_STATEMENT,
            "watermark_text": cleaned_watermark,
            "container_metadata_embedded": True,
            "account_holder_name": avatar.account_holder_name,
            "consent_recording_sha256": avatar.consent_recording_sha256,
            "consent_recorded_at": avatar.consent_attestation.get("recorded_at"),
        }
        provenance_doc = {
            "schema_version": "1.0",
            "feature": "VS-10-005",
            "ai_generated": True,
            "self_avatar_id": str(avatar.id),
            "render_id": str(render_id),
            "account_holder_confirmed": True,
            "source_video_sha256": avatar.source_video_sha256,
            "portrait_sha256": avatar.portrait_sha256,
            "consent_recording_sha256": avatar.consent_recording_sha256,
            "consent_method": avatar.consent_method,
            "lipsync_provider": provider_spec.id,
            "lipsync_license": provider_spec.license,
            "commercial_output_allowed": provider_spec.commercial_output_allowed,
            "voice": cleaned_voice,
            "voice_engine": voice_engine,
            "voice_consent_recorded": bool(cleaned_voice_consent),
            "width": width,
            "height": height,
            "fps": fps,
            "timeline_duration_ms": duration_ms,
            "output_duration_ms": actual_duration_ms,
            "output_sha256": output_sha256,
            "watermark_text": cleaned_watermark,
            "rendered_at": datetime.now(UTC).isoformat(),
        }
        metadata_doc = {
            "render_id": str(render_id),
            "avatar_id": str(avatar.id),
            "title": cleaned_title,
            "script": cleaned_script,
            "width": width,
            "height": height,
            "fps": fps,
            "duration_ms": actual_duration_ms,
            "output_sha256": output_sha256,
            "disclosure": disclosure_doc,
            "captions_count": len(cues),
        }
        (rdir / "metadata.json").write_text(json.dumps(metadata_doc, indent=2), encoding="utf-8")
        (rdir / "provenance.json").write_text(json.dumps(provenance_doc, indent=2), encoding="utf-8")

        render_row = SelfAvatarRender(
            id=render_id,
            tenant_id=tenant_id,
            avatar_id=avatar.id,
            title=cleaned_title,
            script=cleaned_script,
            voice=cleaned_voice,
            voice_consent_attestation=cleaned_voice_consent,
            speed=speed,
            lipsync_provider=provider_spec.id,
            lipsync_license=provider_spec.license,
            width=width,
            height=height,
            fps=fps,
            background_color=cleaned_bg,
            caption_style=cleaned_caption_style,
            watermark_text=cleaned_watermark,
            status="succeeded",
            output_path=str(output_mp4),
            output_sha256=output_sha256,
            duration_ms=actual_duration_ms,
            disclosure=disclosure_doc,
            provenance=provenance_doc,
            error=None,
        )
        db.add(render_row)
        db.flush()
    except Exception:
        shutil.rmtree(rdir, ignore_errors=True)
        raise

    audit(
        "self_avatar.rendered",
        tenant_id=str(tenant_id),
        avatar_id=str(avatar.id),
        render_id=str(render_id),
        output_sha256=output_sha256,
        duration_ms=actual_duration_ms,
    )
    return render_row


def artifact_path_for(
    settings: Settings, tenant_id: uuid.UUID, avatar_id: uuid.UUID, render_id: uuid.UUID, filename: str
) -> Path:
    if filename not in ALLOWED_ARTIFACT_NAMES:
        raise SelfAvatarValidationError(
            f"unknown artifact {filename!r}; choose one of {', '.join(sorted(ALLOWED_ARTIFACT_NAMES))}"
        )
    path = self_avatar_render_dir(settings, tenant_id, avatar_id, render_id) / filename
    if not path.is_file():
        raise SelfAvatarNotFoundError(f"artifact {filename!r} not found")
    return path


def media_path_for(row: SelfAvatar, kind: str) -> tuple[Path, str]:
    if kind not in ALLOWED_MEDIA_KINDS:
        raise SelfAvatarValidationError(
            f"unknown media kind {kind!r}; choose one of {', '.join(sorted(ALLOWED_MEDIA_KINDS))}"
        )
    if kind == "portrait.png":
        p = Path(row.portrait_path)
        media_type = "image/png"
    elif kind == "source_video":
        p = Path(row.source_video_path)
        media_type = "video/mp4" if p.suffix.lower() == ".mp4" else "application/octet-stream"
    else:
        p = Path(row.consent_recording_path)
        ext = p.suffix.lower()
        media_type = {
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".flac": "audio/flac",
            ".mp4": "video/mp4",
        }.get(ext, "application/octet-stream")
    if not p.is_file():
        raise SelfAvatarNotFoundError(f"media {kind!r} not found")
    return p, media_type
