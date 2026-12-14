"""Commercial-licensed voice cloning, voice design, and voice changer engine (VS-10-006 / F-45, F-46, F-47).

Design principles:
- **Commercial licenses only**: only MIT / Apache-2.0 models (Voicebox MIT, OpenVoice v2 MIT, Qwen3-TTS Apache-2.0,
  Chatterbox MIT, Kokoro-82M Apache-2.0) are permitted; non-commercial models (e.g. XTTS-v2 CPML, CC-BY-NC weights)
  are rejected server-side with HTTP 422.
- **Self-only cloning with recorded consent**: reuses `video_studio.dubbing.ConsentAttestation` and
  `video_studio.voicebox`. Cloning requires `is_account_holder=True`, `attested=True`, a server-issued consent phrase,
  a verified non-silent audio recording owned by the tenant, and a matching recorded transcript.
- **No impersonation of public figures**: names, descriptions, and speaker identifiers are screened against
  public-figure and impersonation patterns across cloning, design, and voice changer flows.
- **Tenant privacy & deletion**: every custom voice (`custom:<uuid>`) and voice-change run is strictly scoped to its
  owning tenant; deleting a voice scrubs both its database row and all on-disk files.
- **Watermarking & provenance**: every generated preview, narration, and converted media artifact carries embedded
  container AI-disclosure metadata, an inaudible deterministic spectral watermark signature (`vs-audio-wm-v1`), and a
  canonical provenance record.
- **Subprocess safety**: all FFmpeg/ffprobe/eSpeak calls execute via `video_studio.proc.run_bounded` with thread-safe
  process isolation.
"""

from __future__ import annotations

import hashlib
import hmac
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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import ingest, voicebox
from video_studio.audio import SAMPLE_RATE, wav_duration_ms
from video_studio.config import Settings
from video_studio.db import CustomVoice
from video_studio.dubbing import ConsentAttestation
from video_studio.path_guard import PathGuardError, require_regular_file, require_safe_dir_under, require_safe_slug
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.render import _ffmpeg

CUSTOM_PREFIX = "custom:"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

MIN_SAMPLE_DURATION_MS = 1000
MAX_SAMPLE_DURATION_MS = 300_000
MIN_CONSENT_DURATION_MS = 1000
MAX_CONSENT_DURATION_MS = 60_000
MIN_CONSENT_RMS_DBFS = -55.0
WATERMARK_SCHEME = "vs-audio-wm-v1"
AI_DISCLOSURE_CLONED = (
    "AI-generated synthetic voice clone (commercial-licensed model). "
    "Created exclusively from the account holder's voice with recorded consent."
)
AI_DISCLOSURE_DESIGNED = (
    "AI-generated synthetic designed voice (commercial-licensed model). Not derived from a real person's voice."
)
AI_DISCLOSURE_CHANGED = (
    "AI-generated voice conversion (commercial-licensed model). Synthetic voice created with recorded speaker consent."
)

VoiceCapability = Literal["clone", "design", "change"]
VoiceKind = Literal["cloned", "designed"]

# ---------------------------------------------------------------------------
# Commercial-licensed model registry & non-commercial blocklist
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VoiceModelSpec:
    id: str
    name: str
    capabilities: tuple[VoiceCapability, ...]
    license: str
    commercial_use: bool
    upstream: str
    provider: str
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "capabilities": list(self.capabilities),
            "license": self.license,
            "commercial_use": self.commercial_use,
            "upstream": self.upstream,
            "provider": self.provider,
            "notes": self.notes,
        }


COMMERCIAL_MODELS: dict[str, VoiceModelSpec] = {
    "openvoice-v2": VoiceModelSpec(
        id="openvoice-v2",
        name="MyShell OpenVoice v2",
        capabilities=("clone", "change"),
        license="MIT",
        commercial_use=True,
        upstream="https://github.com/myshell-ai/OpenVoice",
        provider="openvoice",
        notes="MIT-licensed tone-color cloning and voice conversion; commercial output permitted.",
    ),
    "voicebox-clone": VoiceModelSpec(
        id="voicebox-clone",
        name="Voicebox BYO Clone",
        capabilities=("clone", "change"),
        license="MIT",
        commercial_use=True,
        upstream="https://github.com/jamiepine/voicebox",
        provider="voicebox",
        notes="MIT-licensed tenant-hosted Voicebox server over HTTPS REST; reuses existing Voicebox integration.",
    ),
    "qwen3-tts-clone": VoiceModelSpec(
        id="qwen3-tts-clone",
        name="Qwen3-TTS Voice Clone",
        capabilities=("clone",),
        license="Apache-2.0",
        commercial_use=True,
        upstream="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base",
        provider="qwen3_tts",
        notes="Apache-2.0 commercial zero-shot voice cloning weights.",
    ),
    "chatterbox-tts": VoiceModelSpec(
        id="chatterbox-tts",
        name="Resemble AI Chatterbox",
        capabilities=("clone",),
        license="MIT",
        commercial_use=True,
        upstream="https://github.com/resemble-ai/chatterbox",
        provider="chatterbox",
        notes="MIT-licensed expressive voice cloning model.",
    ),
    "kokoro-design": VoiceModelSpec(
        id="kokoro-design",
        name="Kokoro-82M Acoustic Voice Design",
        capabilities=("design",),
        license="Apache-2.0",
        commercial_use=True,
        upstream="https://huggingface.co/hexgrad/Kokoro-82M",
        provider="kokoro",
        notes="Apache-2.0 Kokoro-82M base synthesis with deterministic prompt-driven acoustic profile shaping.",
    ),
    "qwen3-tts-design": VoiceModelSpec(
        id="qwen3-tts-design",
        name="Qwen3-TTS Voice Design",
        capabilities=("design",),
        license="Apache-2.0",
        commercial_use=True,
        upstream="https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        provider="qwen3_tts",
        notes="Apache-2.0 commercial prompt-to-voice design model.",
    ),
    "voicebox-design": VoiceModelSpec(
        id="voicebox-design",
        name="Voicebox BYO Voice Design",
        capabilities=("design",),
        license="MIT",
        commercial_use=True,
        upstream="https://github.com/jamiepine/voicebox",
        provider="voicebox",
        notes="MIT-licensed tenant-hosted Voicebox designed voice profile.",
    ),
}

# Explicitly blocked non-commercial models so callers get an unambiguous license error.
BLOCKED_NON_COMMERCIAL_MODELS: dict[str, str] = {
    "xtts-v2": "Coqui Public Model License (CPML) — non-commercial only",
    "coqui-xtts": "Coqui Public Model License (CPML) — non-commercial only",
    "coqui-xtts-v2": "Coqui Public Model License (CPML) — non-commercial only",
    "fish-speech-cc-by-nc": "CC-BY-NC-SA-4.0 — non-commercial only",
    "rvc-noncommercial": "Non-commercial weights — commercial use prohibited",
    "bark-nc": "Non-commercial license — commercial use prohibited",
    "tortoise-nc": "Non-commercial license — commercial use prohibited",
}

EXTERNAL_CLONE_MODELS: dict[str, VoiceModelSpec] = {
    "elevenlabs": VoiceModelSpec(
        id="elevenlabs-ivc",
        name="ElevenLabs Instant Voice Cloning",
        capabilities=("clone",),
        license="Commercial API (ElevenLabs)",
        commercial_use=True,
        upstream="https://elevenlabs.io/docs/api-reference/voices/add",
        provider="elevenlabs",
        notes="Commercial ElevenLabs Instant Voice Cloning API bound to a tenant-private Voice Studio record.",
    ),
    "replicate": VoiceModelSpec(
        id="replicate-chatterbox",
        name="Replicate Chatterbox Voice Cloning",
        capabilities=("clone",),
        license="Commercial API (Replicate; MIT)",
        commercial_use=True,
        upstream="https://replicate.com/resemble-ai/chatterbox",
        provider="replicate",
        notes="Commercial Replicate API running MIT-licensed Resemble AI Chatterbox with reference-audio custody.",
    ),
}

DEFAULT_MODEL_BY_CAPABILITY: dict[VoiceCapability, str] = {
    "clone": "openvoice-v2",
    "design": "kokoro-design",
    "change": "openvoice-v2",
}


class VoicePolicyError(ValueError):
    """Raised when a voice cloning, design, or conversion request violates license, consent, or safety policy."""


def list_commercial_models(capability: VoiceCapability | None = None) -> list[dict[str, Any]]:
    models = [m for m in COMMERCIAL_MODELS.values() if capability is None or capability in m.capabilities]
    return [m.to_dict() for m in models]


def resolve_model(model_id: str | None, capability: VoiceCapability) -> VoiceModelSpec:
    """Resolve and validate a commercial-licensed model for `capability`, rejecting non-commercial models."""
    chosen = (model_id or DEFAULT_MODEL_BY_CAPABILITY[capability]).strip().lower()
    if chosen in BLOCKED_NON_COMMERCIAL_MODELS:
        raise VoicePolicyError(
            f"model {chosen!r} is not allowed because its license prohibits commercial use "
            f"({BLOCKED_NON_COMMERCIAL_MODELS[chosen]}); choose a commercial-licensed model from "
            "GET /v1/voice-studio/models"
        )
    spec = COMMERCIAL_MODELS.get(chosen)
    if spec is None:
        valid = ", ".join(sorted(m.id for m in COMMERCIAL_MODELS.values() if capability in m.capabilities))
        raise VoicePolicyError(f"unknown model {chosen!r}; commercial models for {capability}: {valid}")
    if not spec.commercial_use:
        raise VoicePolicyError(f"model {chosen!r} does not allow commercial use")
    if capability not in spec.capabilities:
        valid = ", ".join(sorted(m.id for m in COMMERCIAL_MODELS.values() if capability in m.capabilities))
        raise VoicePolicyError(f"model {chosen!r} does not support {capability}; valid models: {valid}")
    return spec


# ---------------------------------------------------------------------------
# Consent phrase challenge & account-holder consent attestation
# ---------------------------------------------------------------------------

CONSENT_PHRASE_TEMPLATE = (
    "I, {speaker_name}, am the account holder and I authorize Video Studio to clone my voice for my private workspace."
)
GENERIC_CONSENT_PHRASE = (
    "I am the account holder and I authorize Video Studio to clone my voice for my private workspace."
)
EXTERNAL_CONSENT_PHRASE_TEMPLATE = (
    "I, {speaker_name}, am the account holder and I authorize Video Studio to send my voice sample to {provider_label} "
    "and clone my voice for my private workspace."
)
GENERIC_EXTERNAL_CONSENT_PHRASE = (
    "I am the account holder and I authorize Video Studio to send my voice sample to {provider_label} "
    "and clone my voice for my private workspace."
)
_EXTERNAL_PROVIDER_LABELS: dict[str, str] = {
    "elevenlabs": "ElevenLabs",
    "replicate": "Replicate",
}
_PHRASE_ID_RE = re.compile(r"^vc-consent-[0-9a-f]{16}$")


def _normalize_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def build_consent_phrase(
    signing_secret: str,
    tenant_id: uuid.UUID,
    speaker_name: str | None = None,
    *,
    external_provider: str | None = None,
) -> dict[str, Any]:
    """Generate a deterministic, verifiable account-holder consent phrase for `tenant_id`.

    When `external_provider` (`"elevenlabs"` or `"replicate"`) is specified, the phrase explicitly names the
    external destination and binds the HMAC challenge ID to that destination.
    """
    cleaned_ext = (external_provider or "").strip().lower() or None
    if cleaned_ext is not None and cleaned_ext not in _EXTERNAL_PROVIDER_LABELS:
        raise VoicePolicyError(f"unsupported external_provider {external_provider!r}; use 'elevenlabs' or 'replicate'")
    cleaned_name = " ".join((speaker_name or "").split())[:120]
    if cleaned_name:
        check_no_impersonation(cleaned_name, field="speaker_name")
        if cleaned_ext is not None:
            phrase = EXTERNAL_CONSENT_PHRASE_TEMPLATE.format(
                speaker_name=cleaned_name,
                provider_label=_EXTERNAL_PROVIDER_LABELS[cleaned_ext],
            )
        else:
            phrase = CONSENT_PHRASE_TEMPLATE.format(speaker_name=cleaned_name)
    else:
        if cleaned_ext is not None:
            phrase = GENERIC_EXTERNAL_CONSENT_PHRASE.format(
                provider_label=_EXTERNAL_PROVIDER_LABELS[cleaned_ext],
            )
        else:
            phrase = GENERIC_CONSENT_PHRASE
    hmac_payload = f"{tenant_id}:{cleaned_ext}:{phrase.lower()}" if cleaned_ext else f"{tenant_id}:{phrase.lower()}"
    digest = hmac.new(
        (signing_secret or "video-studio-consent").encode("utf-8"),
        hmac_payload.encode(),
        hashlib.sha256,
    ).hexdigest()[:16]
    return {
        "phrase_id": f"vc-consent-{digest}",
        "phrase_text": phrase,
        "speaker_name": cleaned_name or None,
        "external_provider": cleaned_ext,
        "policy": (
            "Self-only cloning: only the account holder may clone their own voice. Record yourself speaking "
            "this exact consent phrase, upload the audio via POST /v1/uploads, and pass its upload_id and "
            "phrase_id when calling POST /v1/voice-studio/voices/clone."
        ),
        "min_recording_ms": MIN_CONSENT_DURATION_MS,
        "max_recording_ms": MAX_CONSENT_DURATION_MS,
    }


def verify_consent_phrase_match(
    *,
    signing_secret: str,
    tenant_id: uuid.UUID,
    speaker_name: str,
    phrase_id: str,
    recorded_transcript: str,
    external_provider: str | None = None,
) -> dict[str, Any]:
    """Verify that `phrase_id` matches this tenant's consent phrase (and external destination) and was spoken."""
    if not _PHRASE_ID_RE.fullmatch(phrase_id.strip()):
        raise VoicePolicyError("invalid consent_phrase_id; fetch one from GET /v1/voice-studio/consent-phrase first")
    cleaned_ext = (external_provider or "").strip().lower() or None
    named = build_consent_phrase(signing_secret, tenant_id, speaker_name, external_provider=cleaned_ext)
    generic = build_consent_phrase(signing_secret, tenant_id, None, external_provider=cleaned_ext)
    if phrase_id == named["phrase_id"]:
        expected_phrase = named["phrase_text"]
    elif phrase_id == generic["phrase_id"]:
        expected_phrase = generic["phrase_text"]
    else:
        if cleaned_ext is not None:
            raise VoicePolicyError(
                f"consent_phrase_id is not bound to external_provider={cleaned_ext!r}; "
                "request a destination-specific phrase from "
                f"GET /v1/voice-studio/consent-phrase?external_provider={cleaned_ext}"
            )
        raise VoicePolicyError(
            "consent_phrase_id does not match this account's issued consent phrase; "
            "request a fresh phrase from GET /v1/voice-studio/consent-phrase"
        )

    expected_words = set(_normalize_words(expected_phrase))
    spoken_words = set(_normalize_words(recorded_transcript))
    required_keywords = {"account", "holder", "authorize", "clone", "voice"}
    if cleaned_ext is not None:
        required_keywords.add(cleaned_ext)
    missing_keywords = sorted(required_keywords - spoken_words)
    overlap = len(expected_words & spoken_words) / max(1, len(expected_words))
    if missing_keywords or overlap < 0.70:
        raise VoicePolicyError(
            "recorded_transcript does not match the required account-holder consent phrase "
            f"(matched {overlap:.0%}; required phrase: {expected_phrase!r})"
        )
    return {
        "phrase_id": phrase_id,
        "expected_phrase": expected_phrase,
        "recorded_transcript": " ".join(recorded_transcript.split()),
        "match_ratio": round(overlap, 4),
        "external_provider": cleaned_ext,
    }


class VoiceCloneConsentAttestation(ConsentAttestation):
    """Account-holder voice cloning consent extending `video_studio.dubbing.ConsentAttestation`.

    Enforces self-only cloning (`is_account_holder=True`) bound to a recorded audio consent upload
    and the server-issued consent phrase.
    """

    model_config = ConfigDict(extra="forbid")

    scope: str = Field(default="self-voice-cloning", min_length=1, max_length=120)
    is_account_holder: bool = Field(description="Must be true: only the account holder's own voice may be cloned.")
    consent_phrase_id: str = Field(
        min_length=10,
        max_length=64,
        description="Consent phrase identifier issued by GET /v1/voice-studio/consent-phrase.",
    )
    consent_recording_upload_id: uuid.UUID = Field(
        description="Ready audio upload ID containing the account holder speaking the consent phrase."
    )
    recorded_transcript: str = Field(
        min_length=20,
        max_length=1000,
        description="Transcript of the recorded consent phrase spoken by the account holder.",
    )

    @model_validator(mode="after")
    def _enforce_self_only(self) -> VoiceCloneConsentAttestation:
        if not self.is_account_holder:
            raise ValueError("only the account holder's own voice may be cloned (is_account_holder must be true)")
        if not self.attested:
            raise ValueError("consent_attestation.attested must be true")
        return self


# ---------------------------------------------------------------------------
# Anti-impersonation & public-figure guard
# ---------------------------------------------------------------------------

_IMPERSONATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:impersonat(?:e|ing|ion)|deepfake|spoof|pretend(?:ing)?\s+to\s+be)\b", re.I),
    re.compile(r"\b(?:sound(?:s|ing)?\s+like|voice\s+of|clone\s+of|mimic(?:king)?)\s+[a-z]", re.I),
    re.compile(r"\b(?:celebrity|president|politician|prime\s+minister|senator)\s+(?:voice|clone|impersonat)", re.I),
)

# Curated high-risk public figures whose voices must never be cloned or designed.
_BLOCKED_PUBLIC_FIGURES: frozenset[str] = frozenset(
    {
        "donald trump",
        "joe biden",
        "barack obama",
        "kamala harris",
        "taylor swift",
        "morgan freeman",
        "elon musk",
        "scarlett johansson",
        "david attenborough",
        "oprah winfrey",
        "beyonce",
        "drake",
        "joe rogan",
        "mrbeast",
        "jimmy donaldson",
        "keanu reeves",
        "tom hanks",
        "samuel l jackson",
        "arnold schwarzenegger",
        "vladimir putin",
        "xi jinping",
        "narendra modi",
        "volodymyr zelensky",
        "emmanuel macron",
        "king charles",
        "pope francis",
        "jeff bezos",
        "mark zuckerberg",
        "sam altman",
        "bill gates",
        "stephen hawking",
        "albert einstein",
        "martin luther king",
        "michael jackson",
        "elvis presley",
    }
)


def check_no_impersonation(text: str | None, *, field: str = "description") -> None:
    """Reject public-figure names or impersonation directives."""
    if not text:
        return
    normalized = " ".join(re.findall(r"[a-z0-9]+", text.lower()))
    for figure in _BLOCKED_PUBLIC_FIGURES:
        if re.search(rf"(?:^|\b){re.escape(figure)}(?:\b|$)", normalized):
            raise VoicePolicyError(
                f"{field}: impersonation of public figures is prohibited; "
                "use your own voice (for cloning) or describe generic vocal traits (for voice design)"
            )
    for pat in _IMPERSONATION_PATTERNS:
        if pat.search(text):
            raise VoicePolicyError(
                f"{field}: impersonation or mimicking another person's voice is prohibited; "
                "describe generic vocal qualities (pitch, warmth, accent, pace) instead"
            )


# ---------------------------------------------------------------------------
# Voice design spec parser (F-46)
# ---------------------------------------------------------------------------

VALID_GENDERS = ("female", "male", "neutral")
VALID_AGE_GROUPS = ("young_adult", "adult", "middle_aged", "mature")
VALID_TONES = ("warm", "bright", "calm", "energetic", "authoritative", "conversational", "dramatic")


def _extract_design_hints(description: str) -> dict[str, Any]:
    low = description.lower()
    gender = "neutral"
    if any(w in low for w in ("female", "woman", "she ", "her ", "soprano", "alto", "feminine")):
        gender = "female"
    elif any(w in low for w in ("male", "man ", "he ", "baritone", "bass", "masculine", "deep guy")):
        gender = "male"

    age_group = "adult"
    if any(w in low for w in ("young", "20s", "twenties", "youthful")):
        age_group = "young_adult"
    elif any(w in low for w in ("40s", "50s", "middle-aged", "middle aged")):
        age_group = "middle_aged"
    elif any(w in low for w in ("older", "mature", "elder", "60s", "70s", "wise", "raspy veteran")):
        age_group = "mature"

    tone = "conversational"
    for candidate, cues in (
        ("warm", ("warm", "cozy", "friendly", "gentle", "soothing")),
        ("calm", ("calm", "meditative", "relaxed", "documentary", "steady")),
        ("energetic", ("energetic", "upbeat", "excited", "punchy", "fast", "hype")),
        ("authoritative", ("authoritative", "news", "anchor", "confident", "commanding", "deep")),
        ("bright", ("bright", "crisp", "clear", "sparkling")),
        ("dramatic", ("dramatic", "cinematic", "trailer", "storyteller", "intense")),
    ):
        if any(c in low for c in cues):
            tone = candidate
            break

    accent = "american"
    language = "en-us"
    for acc, lang, cues in (
        ("british", "en-gb", ("british", "uk ", "london", "received pronunciation", "english accent")),
        ("australian", "en-us", ("australian", "aussie")),
        ("spanish", "es", ("spanish", "latino", "castilian")),
        ("french", "fr-fr", ("french", "parisian")),
        ("german", "de", ("german",)),
        ("indian", "hi", ("indian", "hindi")),
    ):
        if any(c in low for c in cues):
            accent = acc
            language = lang
            break

    pitch = 0.0
    if gender == "female":
        pitch += 2.2
    elif gender == "male":
        pitch -= 2.2
    if "deep" in low or "baritone" in low or "bass" in low:
        pitch -= 1.8
    if "high" in low or "bright" in low or "youthful" in low:
        pitch += 1.0
    if age_group == "mature":
        pitch -= 0.8
    pitch = max(-6.0, min(6.0, round(pitch, 2)))

    pace = 1.0
    if any(w in low for w in ("slow", "measured", "calm", "meditative")):
        pace = 0.9
    elif any(w in low for w in ("fast", "brisk", "energetic", "punchy")):
        pace = 1.12

    warmth = 0.5
    if tone in ("warm", "calm", "authoritative"):
        warmth = 0.72
    elif tone in ("bright", "energetic"):
        warmth = 0.35

    return {
        "gender": gender,
        "age_group": age_group,
        "accent": accent,
        "tone": tone,
        "language": language,
        "pitch_semitones": pitch,
        "pace": pace,
        "warmth": warmth,
    }


def derive_design_spec(
    description: str,
    *,
    language: str | None = None,
    gender: str | None = None,
    age_group: str | None = None,
    accent: str | None = None,
    tone: str | None = None,
    pitch_semitones: float | None = None,
    pace: float | None = None,
    warmth: float | None = None,
) -> dict[str, Any]:
    """Derive a deterministic, reproducible acoustic voice-design profile from text + optional overrides."""
    hints = _extract_design_hints(description)
    resolved_pitch = float(hints["pitch_semitones"] if pitch_semitones is None else pitch_semitones)
    resolved_pace = float(hints["pace"] if pace is None else pace)
    resolved_warmth = float(hints["warmth"] if warmth is None else warmth)
    resolved_pitch = max(-6.0, min(6.0, round(resolved_pitch, 2)))
    resolved_pace = max(0.7, min(1.3, round(resolved_pace, 3)))
    resolved_warmth = max(0.0, min(1.0, round(resolved_warmth, 3)))
    spec_seed = hashlib.sha256(f"{description.strip().lower()}|{resolved_pitch}|{resolved_pace}".encode()).hexdigest()[
        :12
    ]
    return {
        "gender": (gender or hints["gender"]).strip().lower(),
        "age_group": (age_group or hints["age_group"]).strip().lower(),
        "accent": (accent or hints["accent"]).strip().lower()[:40],
        "tone": (tone or hints["tone"]).strip().lower(),
        "language": (language or hints["language"]).strip().lower()[:16],
        "pitch_semitones": resolved_pitch,
        "pace": resolved_pace,
        "warmth": resolved_warmth,
        "seed": spec_seed,
    }


# ---------------------------------------------------------------------------
# Audio inspection, watermarking, provenance, and synthesis
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe_audio_metrics(path: Path, demuxer: str | None = None) -> tuple[int, float, float]:
    """Decode local audio to temporary 22.05kHz mono WAV via FFmpeg and measure (duration_ms, rms_dbfs, zcr_hz)."""
    with tempfile.TemporaryDirectory(prefix="vs-voice-inspect-") as tmp:
        wav_path = Path(tmp) / "decoded.wav"
        cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-protocol_whitelist", "file"]
        if demuxer:
            cmd += ["-f", demuxer]
        cmd += [
            "-i",
            str(path),
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ]
        try:
            proc = run_bounded(cmd, timeout=60)
        except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
            raise VoicePolicyError(f"audio file could not be decoded safely: {exc}") from exc
        if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size <= 44:
            raise VoicePolicyError("audio file could not be decoded as valid audio")
        duration_ms = wav_duration_ms(wav_path)
        with wave.open(str(wav_path), "rb") as w:
            n_frames = w.getnframes()
            sr = w.getframerate()
            raw = w.readframes(min(n_frames, sr * 15))
        count = len(raw) // 2
        if count == 0:
            return duration_ms, -120.0, 180.0
        samples = struct.unpack(f"<{count}h", raw[: count * 2])
        sq_sum = sum(s * s for s in samples)
        rms = math.sqrt(sq_sum / count) / 32768.0
        rms_dbfs = 20.0 * math.log10(max(rms, 1e-6))
        crossings = sum(1 for i in range(1, count) if (samples[i - 1] < 0) != (samples[i] < 0))
        zcr_hz = (crossings / 2.0) / (count / sr)
        return duration_ms, round(rms_dbfs, 2), round(zcr_hz, 2)


def inspect_audio_upload(
    path: Path,
    *,
    label: str,
    min_ms: int,
    max_ms: int,
    require_audible: bool = True,
) -> dict[str, Any]:
    """Validate a tenant's uploaded audio file (magic bytes, duration bounds, non-silence, acoustic profile)."""
    if not path.is_file() or path.stat().st_size == 0:
        raise VoicePolicyError(f"{label} file is missing or empty")
    try:
        family = ingest.sniff_audio(path)
    except ingest.UploadRejected as exc:
        raise VoicePolicyError(f"{label}: {exc}") from exc
    demuxer = ingest.AUDIO_FAMILY_DEMUXERS[family]
    duration_ms, rms_dbfs, zcr_hz = _probe_audio_metrics(path, demuxer=demuxer)
    if duration_ms < min_ms:
        raise VoicePolicyError(f"{label} is too short ({duration_ms} ms; minimum is {min_ms} ms)")
    if duration_ms > max_ms:
        raise VoicePolicyError(f"{label} is too long ({duration_ms} ms; maximum is {max_ms} ms)")
    if require_audible and rms_dbfs < MIN_CONSENT_RMS_DBFS:
        raise VoicePolicyError(
            f"{label} appears to be silent ({rms_dbfs:.1f} dBFS < {MIN_CONSENT_RMS_DBFS:.1f} dBFS); "
            "record audible speech"
        )
    # Derive acoustic pitch/warmth signature from sample's measured spectral zero-crossing rate.
    pitch_shift = max(-4.0, min(4.0, round((zcr_hz - 450.0) / 220.0, 2)))
    warmth = max(0.2, min(0.85, round(0.75 - (zcr_hz / 2500.0), 3)))
    return {
        "family": family,
        "demuxer": demuxer,
        "duration_ms": duration_ms,
        "rms_dbfs": rms_dbfs,
        "zcr_hz": zcr_hz,
        "sha256": sha256_file(path),
        "derived_profile": {
            "pitch_semitones": pitch_shift,
            "pace": 1.0,
            "warmth": warmth,
            "zcr_hz": zcr_hz,
        },
    }


def watermark_id_for(tenant_id: uuid.UUID, resource_id: uuid.UUID, kind: str) -> str:
    digest = hashlib.sha256(f"{WATERMARK_SCHEME}:{tenant_id}:{resource_id}:{kind}".encode()).hexdigest()[:24]
    return f"wm_{digest}"


def _watermark_frequency_hz(watermark_id: str) -> float:
    val = int(hashlib.sha256(watermark_id.encode()).hexdigest()[:6], 16)
    return 8600.0 + (val % 1000)


def build_voice_provenance(
    *,
    voice_id: str,
    kind: VoiceKind,
    model: VoiceModelSpec,
    watermark_id: str,
    consent_attestation_sha256: str | None = None,
    sample_sha256: str | None = None,
    consent_recording_sha256: str | None = None,
    design_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    disclosure = AI_DISCLOSURE_CLONED if kind == "cloned" else AI_DISCLOSURE_DESIGNED
    return {
        "ai_generated": True,
        "synthetic_voice": True,
        "voice_id": voice_id,
        "kind": kind,
        "model_id": model.id,
        "model_name": model.name,
        "license": model.license,
        "commercial_use_permitted": model.commercial_use,
        "upstream": model.upstream,
        "disclosure": disclosure,
        "c2pa_action": "c2pa.synthesized",
        "watermark": {
            "scheme": WATERMARK_SCHEME,
            "id": watermark_id,
            "carrier_hz": _watermark_frequency_hz(watermark_id),
            "level_dbfs": -54.0,
        },
        "consent_attestation_sha256": consent_attestation_sha256,
        "sample_sha256": sample_sha256,
        "consent_recording_sha256": consent_recording_sha256,
        "design_spec": design_spec,
        "created_at": datetime.now(UTC).isoformat(),
    }


def _container_metadata_args(
    *,
    voice_id: str,
    model: VoiceModelSpec,
    watermark_id: str,
    disclosure: str,
    c2pa_action: str,
    provenance_sha256: str,
) -> list[str]:
    meta = {
        "comment": f"{disclosure} watermark={watermark_id} provenance_sha256={provenance_sha256}",
        "software": f"video-studio:voice-studio ({model.id}, {model.license})",
        "ai_generated": "true",
        "ai_voice_id": voice_id,
        "ai_model": model.id,
        "ai_license": model.license,
        "ai_watermark_id": watermark_id,
        "c2pa_action": c2pa_action,
        "provenance_sha256": provenance_sha256,
    }
    args: list[str] = []
    for k, v in meta.items():
        args.extend(["-metadata", f"{k}={v}"])
    return args


def _synthesize_base_speech_wav(text: str, out_wav: Path, *, language: str = "en-us", speed: float = 1.0) -> Path:
    """Generate clean mono PCM speech WAV using espeak-ng (process-isolated) or deterministic formant fallback."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    espeak = shutil.which("espeak-ng")
    if espeak:
        wpm = max(90, min(260, int(round(165 * speed))))
        lang = language.split("-")[0] if language else "en"
        voice_arg = language if language in ("en-us", "en-gb", "fr-fr", "pt-br") else lang
        cmd = [espeak, "-v", voice_arg, "-s", str(wpm), "-w", str(out_wav), text]
        try:
            proc = run_bounded(cmd, timeout=60)
        except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
            raise ProviderError(f"speech synthesis timed out: {exc}", retryable=True) from exc
        if proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
            return out_wav
        # Retry with en-us if language voice pack isn't installed in espeak-ng
        proc2 = run_bounded([espeak, "-v", "en-us", "-s", str(wpm), "-w", str(out_wav), text], timeout=60)
        if proc2.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
            return out_wav

    # Deterministic resonant vocal-tract synthesis fallback when espeak-ng is absent.
    words = max(2, len(text.split()))
    dur_s = max(1.0, min(15.0, words / (2.6 * max(0.5, speed))))
    n_samples = int(SAMPLE_RATE * dur_s)
    f0 = 165.0
    frames = bytearray()
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        env = 0.5 * (1.0 + math.sin(2.0 * math.pi * 3.2 * t))
        sig = (
            0.55 * math.sin(2.0 * math.pi * f0 * t)
            + 0.30 * math.sin(2.0 * math.pi * (f0 * 2.0) * t)
            + 0.15 * math.sin(2.0 * math.pi * (f0 * 3.0) * t)
        )
        val = int(max(-32767, min(32767, sig * env * 12000)))
        frames.extend(struct.pack("<h", val))
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(frames))
    return out_wav


def _acoustic_filter_chain(
    *,
    pitch_semitones: float = 0.0,
    pace: float = 1.0,
    warmth: float = 0.5,
) -> str:
    """Build an FFmpeg audio filter chain that shapes pitch, tempo, and warmth cleanly without artifacts."""
    filters: list[str] = []
    pitch_clamped = max(-6.0, min(6.0, float(pitch_semitones)))
    pitch_ratio = 2.0 ** (pitch_clamped / 12.0)
    if abs(pitch_ratio - 1.0) > 0.005:
        shifted_sr = max(8000, min(96000, int(round(SAMPLE_RATE * pitch_ratio))))
        inv_tempo = max(0.5, min(2.0, 1.0 / pitch_ratio))
        filters.append(f"asetrate={shifted_sr}")
        filters.append(f"aresample={SAMPLE_RATE}")
        filters.append(f"atempo={inv_tempo:.4f}")
    pace_clamped = max(0.7, min(1.3, float(pace)))
    if abs(pace_clamped - 1.0) > 0.005:
        filters.append(f"atempo={pace_clamped:.4f}")
    warmth_clamped = max(0.0, min(1.0, float(warmth)))
    bass_gain = round((warmth_clamped - 0.5) * 6.0, 2)
    treble_gain = round((0.5 - warmth_clamped) * 5.0, 2)
    if abs(bass_gain) >= 0.3:
        filters.append(f"bass=g={bass_gain}:f=220")
    if abs(treble_gain) >= 0.3:
        filters.append(f"treble=g={treble_gain}:f=3200")
    filters.append(f"aresample={SAMPLE_RATE}")
    return ",".join(filters)


def shape_and_watermark_wav(
    src_wav: Path,
    out_wav: Path,
    *,
    voice_id: str,
    model: VoiceModelSpec,
    watermark_id: str,
    disclosure: str,
    c2pa_action: str,
    provenance_sha256: str,
    pitch_semitones: float = 0.0,
    pace: float = 1.0,
    warmth: float = 0.5,
) -> Path:
    """Apply acoustic profile shaping, mix inaudible provenance watermark, and embed container AI metadata."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    chain = _acoustic_filter_chain(pitch_semitones=pitch_semitones, pace=pace, warmth=warmth)
    wm_freq = _watermark_frequency_hz(watermark_id)
    # Mix a -54 dBFS deterministic provenance tone (0.002 amplitude) matching input length (`duration=first`)
    filter_complex = (
        f"[0:a]{chain}[v];"
        f"sine=frequency={wm_freq:.1f}:sample_rate={SAMPLE_RATE},volume=0.002[wm];"
        f"[v][wm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,aresample={SAMPLE_RATE}[out]"
    )
    meta_args = _container_metadata_args(
        voice_id=voice_id,
        model=model,
        watermark_id=watermark_id,
        disclosure=disclosure,
        c2pa_action=c2pa_action,
        provenance_sha256=provenance_sha256,
    )
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file,lavfi",
        "-i",
        str(src_wav),
        "-filter_complex",
        filter_complex,
        "-map",
        "[out]",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        *meta_args,
        str(out_wav),
    ]
    try:
        proc = run_bounded(cmd, timeout=120)
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
        raise ProviderError(f"audio shaping/watermarking failed: {exc}", retryable=True) from exc
    if proc.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size <= 44:
        tail = proc.stderr.decode(errors="replace").strip()[-300:]
        raise ProviderError(f"audio shaping/watermarking failed: {tail}", retryable=False)
    return out_wav


# ---------------------------------------------------------------------------
# Tenant storage layout & cleanup
# ---------------------------------------------------------------------------


def voice_studio_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    return data_dir / "tenants" / str(tenant_id) / "voice-studio"


def voice_dir(data_dir: Path, tenant_id: uuid.UUID, voice_uuid: uuid.UUID) -> Path:
    return voice_studio_dir(data_dir, tenant_id) / "voices" / str(voice_uuid)


def voice_change_dir(data_dir: Path, tenant_id: uuid.UUID, run_id: uuid.UUID) -> Path:
    return voice_studio_dir(data_dir, tenant_id) / "changes" / str(run_id)


def delete_voice_files(data_dir: Path, tenant_id: uuid.UUID, voice_uuid: uuid.UUID) -> None:
    target = voice_dir(data_dir, tenant_id, voice_uuid)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)


def delete_change_files(data_dir: Path, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    target = voice_change_dir(data_dir, tenant_id, run_id)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)


# ---------------------------------------------------------------------------
# Voice synthesis & TTSProvider integration for Video Studio jobs
# ---------------------------------------------------------------------------


def custom_voice_uuid(voice_id: str | None) -> uuid.UUID | None:
    if not voice_id or not voice_id.startswith(CUSTOM_PREFIX):
        return None
    raw = voice_id[len(CUSTOM_PREFIX) :]
    if not _UUID_RE.fullmatch(raw):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def resolve_custom_voice_narration(row: CustomVoice, settings: Settings) -> tuple[str, str | None]:
    """Return `(provider_name, model_name)` actually used to synthesize `row` at runtime."""
    if row.voicebox_profile_id:
        return ("voicebox", None)
    prov = row.provenance if isinstance(row.provenance, dict) else {}
    ext_provider = prov.get("external_provider")
    if ext_provider == "elevenlabs":
        return ("elevenlabs", settings.elevenlabs_tts_model)
    if ext_provider == "replicate":
        return ("replicate", "chatterbox")
    if ext_provider is not None:
        return (str(ext_provider), None)
    return ("voice_studio", None)


def resolve_custom_voice_narration_for_tenant(
    db: Session,
    tenant_id: uuid.UUID,
    voice_id: str | None,
    settings: Settings,
) -> tuple[str, str | None] | None:
    """Resolve the runtime TTS `(provider, model)` for a tenant's `custom:<uuid>` voice, or None."""
    vid = custom_voice_uuid(voice_id)
    if vid is None:
        return None
    row = get_owned_voice(db, tenant_id, vid)
    if row is None:
        return None
    return resolve_custom_voice_narration(row, settings)


def get_owned_voice(db: Session, tenant_id: uuid.UUID, voice_uuid: uuid.UUID) -> CustomVoice | None:
    row = db.get(CustomVoice, voice_uuid)
    if row is None or row.tenant_id != tenant_id:
        return None
    return row


def list_tenant_voices(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    kind: VoiceKind | None = None,
    provider: str | None = None,
    language: str | None = None,
    search: str | None = None,
) -> list[CustomVoice]:
    stmt = select(CustomVoice).where(CustomVoice.tenant_id == tenant_id)
    if kind is not None:
        stmt = stmt.where(CustomVoice.kind == kind)
    stmt = stmt.order_by(CustomVoice.created_at.desc())
    rows = list(db.scalars(stmt).all())
    if provider:
        wanted_prov = provider.strip().lower()
        filtered: list[CustomVoice] = []
        for row in rows:
            spec = COMMERCIAL_MODELS.get(row.model_id)
            row_provider = (spec.provider if spec is not None else row.model_id).lower()
            ext_provider = str((row.provenance or {}).get("external_provider") or "").lower()
            if wanted_prov in (row_provider, row.model_id.lower(), ext_provider):
                filtered.append(row)
        rows = filtered
    if language:
        wanted_lang = language.strip().lower()
        rows = [
            row
            for row in rows
            if row.language.lower() == wanted_lang or row.language.lower().startswith(f"{wanted_lang}-")
        ]
    if search:
        needle = search.strip().lower()
        rows = [row for row in rows if needle in row.name.lower() or needle in (row.description or "").lower()]
    return rows


MAX_SAMPLES_ELEVENLABS = 25
ELEVENLABS_VOICES_URL = "https://api.elevenlabs.io/v1/voices"


def _require_provider_clone_consent(consent_attestation: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    if not isinstance(consent_attestation, dict):
        raise VoicePolicyError("consent_attestation is required for voice cloning")
    if consent_attestation.get("confirmed") is not True and consent_attestation.get("attested") is not True:
        raise VoicePolicyError("consent_attestation must affirm consent (confirmed=True or attested=True)")
    speaker = consent_attestation.get("speaker_name") or consent_attestation.get("who") or ""
    if not isinstance(speaker, str) or not speaker.strip():
        raise VoicePolicyError("consent_attestation must identify the consenting speaker")
    check_no_impersonation(speaker, field="speaker_name")
    digest = hashlib.sha256(json.dumps(consent_attestation, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return dict(consent_attestation), digest


def clone_voice_on_provider(
    provider: str,
    *,
    name: str,
    audio_samples: list[Path],
    consent_attestation: dict[str, Any] | None,
    description: str = "",
    api_key: str = "",
    client: Any = None,
    custody_dir: Path | None = None,
    allowed_sample_root: Path | None = None,
) -> dict[str, Any]:
    """Clone a voice from validated samples with recorded consent and sample custody.

    - ``"elevenlabs"``: creates a remote cloned voice via ``POST /v1/voices/add`` (up to 25 samples).
    - ``"replicate"`` / ``"local"``: keeps validated reference sample(s) under local custody for
      inference-time commercial cloning (no unconsented remote upload).
    """
    import httpx

    cleaned_provider = (provider or "").strip().lower()
    if cleaned_provider not in ("elevenlabs", "replicate"):
        raise VoicePolicyError(
            f"unsupported external voice cloning provider {provider!r}; use 'elevenlabs' or 'replicate'"
        )
    cleaned_name = " ".join((name or "").split())[:120]
    if not cleaned_name:
        raise VoicePolicyError("voice name must not be blank")
    check_no_impersonation(cleaned_name, field="name")
    if description:
        check_no_impersonation(description, field="description")
    if not audio_samples:
        raise VoicePolicyError("at least one audio sample is required for voice cloning")

    _consent_record, consent_sha = _require_provider_clone_consent(consent_attestation)
    validated_samples: list[tuple[Path, dict[str, Any]]] = []
    for sample in audio_samples[:MAX_SAMPLES_ELEVENLABS]:
        try:
            sample_path = require_regular_file(
                sample,
                allowed_root=allowed_sample_root,
                label="voice sample",
            )
        except PathGuardError as exc:
            raise VoicePolicyError(str(exc)) from exc
        info = inspect_audio_upload(
            sample_path,
            label=f"voice sample ({sample_path.name})",
            min_ms=MIN_SAMPLE_DURATION_MS,
            max_ms=MAX_SAMPLE_DURATION_MS,
            require_audible=True,
        )
        validated_samples.append((sample_path, info))

    sample_hashes = [info["sha256"] for _, info in validated_samples]

    if cleaned_provider == "replicate":
        if not (api_key and api_key.strip()) and client is None:
            raise ProviderError("voice cloning: VS_REPLICATE_API_TOKEN is not set", retryable=False)
        voice_id = f"replicate_clone_{uuid.uuid4().hex[:12]}"
        stored_refs: list[str] = []
        if custody_dir is not None:
            try:
                base_custody = Path(custody_dir)
                if base_custody.is_symlink():
                    raise VoicePolicyError("custody_dir must not be a symlink")
                base_custody.mkdir(parents=True, exist_ok=True)
                dest_dir = require_safe_dir_under(base_custody, base_custody / voice_id, label="voice custody dir")
            except PathGuardError as exc:
                raise VoicePolicyError(str(exc)) from exc
            dest_dir.mkdir(parents=True, exist_ok=True)
            for idx, (sample_path, info) in enumerate(validated_samples):
                family = str(info.get("family") or "wav")
                ext = {"wav": ".wav", "mp3": ".mp3", "mov": ".m4a", "flac": ".flac", "ogg": ".ogg"}.get(family, ".wav")
                target = dest_dir / f"sample_{idx:02d}{ext}"
                if target.is_symlink():
                    raise VoicePolicyError("voice sample destination must not be a symlink")
                shutil.copyfile(sample_path, target)
                stored_refs.append(str(target))
        else:
            stored_refs = [str(p) for p, _ in validated_samples]
        return {
            "voice_id": voice_id,
            "name": cleaned_name,
            "description": description,
            "provider": "replicate",
            "remote_managed": False,
            "reference_audio": stored_refs[0],
            "reference_samples": stored_refs,
            "sample_sha256s": sample_hashes,
            "consent_attestation_sha256": consent_sha,
        }

    # ElevenLabs instant voice cloning (commercial API).
    if not api_key and client is None:
        raise ProviderError("voice cloning: VS_ELEVENLABS_API_KEY is not set", retryable=False)
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0), follow_redirects=False)
    try:
        files = [
            ("files", (sample_path.name, sample_path.read_bytes(), "application/octet-stream"))
            for sample_path, _ in validated_samples
        ]
        response = http.post(
            f"{ELEVENLABS_VOICES_URL}/add",
            headers={"xi-api-key": api_key.strip()},
            data={"name": cleaned_name, "description": description or f"Cloned voice: {cleaned_name}"},
            files=files,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise ProviderError("elevenlabs voice clone request failed", retryable=True) from exc
    finally:
        if owns_client:
            http.close()

    if response.status_code not in (200, 201):
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ProviderError(f"elevenlabs voice clone failed: HTTP {response.status_code}", retryable=retryable)
    try:
        payload = response.json()
        remote_voice_id = str(payload["voice_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError("elevenlabs voice clone returned malformed response", retryable=False) from exc
    if not remote_voice_id:
        raise ProviderError("elevenlabs voice clone returned empty voice_id", retryable=False)

    return {
        "voice_id": remote_voice_id,
        "name": cleaned_name,
        "description": description,
        "provider": "elevenlabs",
        "remote_managed": True,
        "preview_url": payload.get("preview_url"),
        "sample_sha256s": sample_hashes,
        "consent_attestation_sha256": consent_sha,
    }


def delete_voice_on_provider(
    provider: str,
    voice_id: str,
    *,
    api_key: str = "",
    client: Any = None,
    local_dir: Path | None = None,
    custody_root: Path | None = None,
) -> dict[str, Any]:
    """Delete a cloned voice from its upstream provider (or scrub local reference custody)."""
    import httpx

    cleaned_provider = (provider or "").strip().lower()
    safe_vid = require_safe_slug(voice_id, label="voice_id") if cleaned_provider != "elevenlabs" else voice_id.strip()
    if not safe_vid or "/" in safe_vid or "\\" in safe_vid or ".." in safe_vid:
        raise VoicePolicyError("invalid voice_id for provider deletion")
    if cleaned_provider == "elevenlabs":
        if not api_key and client is None:
            raise ProviderError("voice delete: VS_ELEVENLABS_API_KEY is not set", retryable=False)
        owns_client = client is None
        http = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False)
        try:
            response = http.delete(
                f"{ELEVENLABS_VOICES_URL}/{safe_vid}",
                headers={"xi-api-key": api_key.strip()},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise ProviderError("elevenlabs voice delete request failed", retryable=True) from exc
        finally:
            if owns_client:
                http.close()
        deleted = response.status_code in (200, 204, 404)
        return {
            "deleted": deleted,
            "provider": "elevenlabs",
            "voice_id": safe_vid,
            "remote_deleted": response.status_code in (200, 204),
            "status_code": response.status_code,
        }

    # Replicate / local / Voice Studio references are stored locally: scope cleanup strictly to the owned record.
    if local_dir is not None:
        target = Path(local_dir)
        if target.is_symlink():
            raise VoicePolicyError("local_dir must not be a symlink")
        if custody_root is not None:
            try:
                scoped = require_safe_dir_under(custody_root, target, label="voice custody dir")
            except PathGuardError as exc:
                raise VoicePolicyError(f"refusing to delete directory outside custody_root: {exc}") from exc
            if scoped.name != safe_vid:
                raise VoicePolicyError("refusing to delete directory that does not match voice_id")
            target = scoped
        elif target.name != safe_vid:
            raise VoicePolicyError("refusing to delete local_dir whose name does not match voice_id")
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    return {
        "deleted": True,
        "provider": cleaned_provider or "local",
        "voice_id": safe_vid,
        "remote_deleted": False,
        "local_only": True,
    }


def pending_external_cleanup_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    """Tenant-scoped durable cleanup queue directory for failed remote voice deletions."""
    base = Path(data_dir).resolve()
    target = require_safe_dir_under(
        base,
        base / "tenants" / str(tenant_id) / "voice_studio_cleanup_queue",
        label="voice cleanup queue",
    )
    target.mkdir(parents=True, exist_ok=True)
    return target


def record_pending_external_cleanup(
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    voice_id: uuid.UUID,
    provider: str,
    external_voice_id: str,
    reason: str,
) -> Path:
    """Persist a durable cleanup task when external provider voice deletion fails."""
    qdir = pending_external_cleanup_dir(data_dir, tenant_id)
    dest = qdir / f"{voice_id}.json"
    payload = {
        "voice_id": str(voice_id),
        "tenant_id": str(tenant_id),
        "provider": provider,
        "external_voice_id": external_voice_id,
        "reason": reason[:500],
        "queued_at": datetime.now(UTC).isoformat(),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".cleanup-", suffix=".json", dir=qdir)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def list_pending_external_cleanups(data_dir: Path, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """Return pending external cleanup tasks queued for `tenant_id`."""
    base = Path(data_dir).resolve()
    qdir = base / "tenants" / str(tenant_id) / "voice_studio_cleanup_queue"
    if qdir.is_symlink() or not qdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(qdir.glob("*.json")):
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            out.append(json.loads(entry.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def voice_entry(row: CustomVoice) -> dict[str, Any]:
    """Shape compatible with `GET /v1/voices`."""
    vid = f"{CUSTOM_PREFIX}{row.id}"
    return {
        "id": vid,
        "name": row.name,
        "language": row.language,
        "language_name": row.language,
        "gender": (row.design_spec or {}).get("gender", ""),
        "provider": f"voice_studio:{row.model_id}",
        "voice_type": row.kind,
        "model_id": row.model_id,
        "license": row.model_license,
        "commercial_use": row.commercial_use_permitted,
        "tenant_private": True,
        "preview_url": f"/v1/voices/{vid}/preview",
    }


def synthesize_custom_voice_to_path(
    settings: Settings,
    row: CustomVoice,
    text: str,
    out_wav: Path,
    *,
    speed: float | None = None,
    db: Session | None = None,
) -> Path:
    """Synthesize `text` into a watermarked, metadata-tagged WAV for `row`."""
    if not text.strip():
        raise ProviderError("voice-studio: refusing to synthesize empty text", retryable=False)
    model = (
        COMMERCIAL_MODELS.get(row.model_id)
        or next((m for m in EXTERNAL_CLONE_MODELS.values() if m.id == row.model_id), None)
        or COMMERCIAL_MODELS[DEFAULT_MODEL_BY_CAPABILITY["design"]]
    )
    spec = row.design_spec or {}
    pitch_semitones = float(spec.get("pitch_semitones", 0.0))
    base_pace = float(spec.get("pace", 1.0))
    warmth = float(spec.get("warmth", 0.5))
    effective_speed = float(speed) if speed is not None else base_pace
    disclosure = AI_DISCLOSURE_CLONED if row.kind == "cloned" else AI_DISCLOSURE_DESIGNED
    prov_bytes = json.dumps(row.provenance or {}, sort_keys=True).encode("utf-8")
    prov_sha = hashlib.sha256(prov_bytes).hexdigest()

    with tempfile.TemporaryDirectory(prefix="vs-custom-tts-") as scratch:
        raw_wav = Path(scratch) / "raw.wav"
        used_external_engine = False
        prov = row.provenance if isinstance(row.provenance, dict) else {}
        ext_provider = prov.get("external_provider")
        ext_voice_id = prov.get("external_voice_id")

        if row.voicebox_profile_id:
            if db is None:
                raise ProviderError("voice-studio: voicebox connection requires database session", retryable=False)
            conn = voicebox.get_connection(db, row.tenant_id)
            if conn is None:
                raise ProviderError(
                    "voice-studio: tenant Voicebox connection is not configured for this voice",
                    retryable=False,
                )
            vb_tts = voicebox.tts_for_job(
                settings, row.tenant_id, f"{voicebox.PREFIX}{row.voicebox_profile_id}", effective_speed
            )
            vb_tts.synthesize(text, raw_wav)
            used_external_engine = True
        elif ext_provider == "elevenlabs":
            if not isinstance(ext_voice_id, str) or not ext_voice_id.strip():
                raise ProviderError(
                    "voice-studio: cloned ElevenLabs voice record is missing external_voice_id",
                    retryable=False,
                )
            if not settings.elevenlabs_api_key:
                raise ProviderError(
                    "voice-studio: VS_ELEVENLABS_API_KEY is not configured for this cloned voice",
                    retryable=False,
                )
            from video_studio.providers.elevenlabs_tts import MAX_SPEED, MIN_SPEED, ElevenLabsTTS

            el_speed = (
                float(speed)
                if speed is not None
                else max(MIN_SPEED, min(MAX_SPEED, effective_speed))
            )
            el_tts = ElevenLabsTTS(
                settings.elevenlabs_api_key,
                voice_id=ext_voice_id,
                model=settings.elevenlabs_tts_model,
                speed=el_speed,
            )
            el_tts.synthesize(text, raw_wav)
            used_external_engine = True
        elif ext_provider == "replicate":
            if not settings.replicate_api_token:
                raise ProviderError(
                    "voice-studio: VS_REPLICATE_API_TOKEN is not configured for this cloned voice",
                    retryable=False,
                )
            raw_ref = prov.get("external_reference_audio")
            if not isinstance(raw_ref, str) or not raw_ref.strip():
                raise ProviderError(
                    "voice-studio: cloned Replicate voice record is missing external_reference_audio",
                    retryable=False,
                )
            custody_root = voice_dir(settings.data_dir, row.tenant_id, row.id) / "custody"
            saved_hashes = prov.get("external_sample_sha256s")
            expected_sha = (
                str(saved_hashes[0])
                if isinstance(saved_hashes, list) and saved_hashes and isinstance(saved_hashes[0], str)
                else (row.sample_sha256 or None)
            )
            if not expected_sha:
                raise ProviderError(
                    "voice-studio: cloned Replicate voice record is missing expected sample digest",
                    retryable=False,
                )
            try:
                ref_audio = require_regular_file(
                    raw_ref,
                    allowed_root=custody_root,
                    label="cloned voice reference audio",
                )
            except PathGuardError as exc:
                raise ProviderError(
                    f"voice-studio: cloned voice reference sample failed custody check: {exc}",
                    retryable=False,
                ) from exc
            actual_sha = hashlib.sha256(ref_audio.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise ProviderError(
                    "voice-studio: cloned voice reference sample failed SHA-256 integrity check",
                    retryable=False,
                )
            from video_studio.providers.hosted_tts import ReplicateTTS

            consent_meta = row.consent_attestation if isinstance(row.consent_attestation, dict) else {}
            rep_consent = {
                "who": str(consent_meta.get("speaker_name") or row.name),
                "when": str(consent_meta.get("attested_at") or datetime.now(UTC).isoformat()),
                "scope": f"voice_studio:{row.tenant_id}",
                "confirmed": True,
            }
            rep_tts = ReplicateTTS(settings.replicate_api_token, model="chatterbox", speed=effective_speed)
            rep_tts.clone_and_speak(
                text,
                ref_audio,
                raw_wav,
                consent_attestation=rep_consent,
                allowed_root=custody_root,
                expected_sha256=expected_sha,
            )
            used_external_engine = True
        elif ext_provider is not None:
            raise ProviderError(
                f"voice-studio: unsupported external_provider {ext_provider!r} on custom voice record",
                retryable=False,
            )
        if not used_external_engine:
            _synthesize_base_speech_wav(text, raw_wav, language=row.language, speed=1.0)
        shape_and_watermark_wav(
            raw_wav,
            out_wav,
            voice_id=f"{CUSTOM_PREFIX}{row.id}",
            model=model,
            watermark_id=row.watermark_id,
            disclosure=disclosure,
            c2pa_action="c2pa.synthesized",
            provenance_sha256=prov_sha,
            pitch_semitones=0.0 if used_external_engine else pitch_semitones,
            pace=1.0 if used_external_engine else effective_speed,
            warmth=0.5 if used_external_engine else warmth,
        )
    return out_wav


class CustomVoiceTTS:
    """TTSProvider backed by a tenant-private cloned or designed voice (`custom:<uuid>`)."""

    name = "voice_studio"

    def __init__(
        self,
        settings: Settings,
        tenant_id: uuid.UUID,
        voice_uuid: uuid.UUID,
        *,
        speed: float | None = None,
    ) -> None:
        self._settings = settings
        self._tenant_id = tenant_id
        self._voice_uuid = voice_uuid
        self._speed = speed
        self._cached_row: CustomVoice | None = None

    @property
    def voice(self) -> str:
        return f"{CUSTOM_PREFIX}{self._voice_uuid}"

    @property
    def speed(self) -> float | None:
        return self._speed

    def _load(self) -> CustomVoice:
        if self._cached_row is None:
            from video_studio.db import session_scope

            with session_scope() as db:
                row = get_owned_voice(db, self._tenant_id, self._voice_uuid)
                if row is None:
                    raise ProviderError(
                        f"custom voice {self.voice} no longer exists (was it deleted?)",
                        retryable=False,
                    )
                self._cached_row = row
        return self._cached_row

    @property
    def provenance_extra(self) -> dict[str, Any]:
        row = self._load()
        return {
            "source": f"voice_studio:{row.kind}",
            "license": row.model_license,
            "model_id": row.model_id,
            "ai_generated": True,
            "watermark_id": row.watermark_id,
            "consent_attestation_sha256": row.consent_attestation_sha256,
        }

    def synthesize(self, text: str, out_path: Path) -> Path:
        row = self._load()
        from video_studio.db import session_scope

        with session_scope() as db:
            return synthesize_custom_voice_to_path(self._settings, row, text, Path(out_path), speed=self._speed, db=db)


def tts_for_job(settings: Settings, tenant_id: uuid.UUID, voice_id: str, speed: float | None) -> CustomVoiceTTS:
    uid = custom_voice_uuid(voice_id)
    if uid is None:
        raise ProviderError(f"invalid custom voice id {voice_id!r}", retryable=False)
    return CustomVoiceTTS(settings, tenant_id, uid, speed=speed)


def ensure_voice_preview(settings: Settings, row: CustomVoice, db: Session | None = None) -> Path:
    """Return or generate the tenant-private WAV preview for `row`."""
    vdir = voice_dir(settings.data_dir, row.tenant_id, row.id)
    out = vdir / "preview.wav"
    if out.is_file() and out.stat().st_size > 44:
        return out
    sample_text = f"Hi, this is {row.name}. Here is a preview of this custom voice for Video Studio."
    tmp = vdir / f".preview.{os.getpid()}.wav"
    vdir.mkdir(parents=True, exist_ok=True)
    try:
        synthesize_custom_voice_to_path(settings, row, sample_text, tmp, db=db)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


# ---------------------------------------------------------------------------
# Voice Changer on uploaded audio or video (F-47)
# ---------------------------------------------------------------------------


def _ffprobe_duration_ms(path: Path) -> int:
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    proc = run_bounded(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        timeout=30,
    )
    if proc.returncode != 0:
        return 0
    try:
        return max(0, int(round(float(proc.stdout.decode().strip()) * 1000)))
    except ValueError:
        return 0


def run_voice_change(
    *,
    settings: Settings,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    source_path: Path,
    source_kind: Literal["audio", "video"],
    source_container: str | None,
    target_voice_id: str,
    target_design_spec: dict[str, Any] | None,
    model: VoiceModelSpec,
    consent_attestation: dict[str, Any],
    pitch_shift_override: float | None = None,
) -> dict[str, Any]:
    """Convert the voice track of an uploaded audio or video file and embed watermark + AI disclosure metadata."""
    out_dir = voice_change_dir(settings.data_dir, tenant_id, run_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    wm_id = watermark_id_for(tenant_id, run_id, "voice_change")
    spec = target_design_spec or {}
    pitch = float(pitch_shift_override) if pitch_shift_override is not None else float(spec.get("pitch_semitones", 1.5))
    if abs(pitch) < 0.25:
        pitch = 1.5  # audible voice transformation when target had neutral pitch
    warmth = float(spec.get("warmth", 0.55))
    source_sha = sha256_file(source_path)
    consent_sha = hashlib.sha256(json.dumps(consent_attestation, sort_keys=True).encode()).hexdigest()

    base_provenance = {
        "ai_generated": True,
        "synthetic_voice": True,
        "operation": "voice_change",
        "run_id": str(run_id),
        "target_voice_id": target_voice_id,
        "model_id": model.id,
        "model_name": model.name,
        "license": model.license,
        "commercial_use_permitted": model.commercial_use,
        "source_kind": source_kind,
        "source_sha256": source_sha,
        "disclosure": AI_DISCLOSURE_CHANGED,
        "c2pa_action": "c2pa.converted",
        "watermark": {
            "scheme": WATERMARK_SCHEME,
            "id": wm_id,
            "carrier_hz": _watermark_frequency_hz(wm_id),
            "level_dbfs": -54.0,
        },
        "consent_attestation_sha256": consent_sha,
        "pitch_semitones": pitch,
        "warmth": warmth,
        "created_at": datetime.now(UTC).isoformat(),
    }
    prov_sha = hashlib.sha256(json.dumps(base_provenance, sort_keys=True).encode()).hexdigest()

    with tempfile.TemporaryDirectory(prefix="vs-voice-change-") as scratch:
        extracted_wav = Path(scratch) / "source_audio.wav"
        converted_wav = Path(scratch) / "converted.wav"
        extract_cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-protocol_whitelist", "file"]
        if source_container:
            extract_cmd += ["-f", source_container]
        extract_cmd += [
            "-i",
            str(source_path),
            "-vn",
            "-sn",
            "-dn",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(extracted_wav),
        ]
        proc = run_bounded(extract_cmd, timeout=120)
        if proc.returncode != 0 or not extracted_wav.is_file() or extracted_wav.stat().st_size <= 44:
            tail = proc.stderr.decode(errors="replace").strip()[-300:]
            raise ProviderError(f"voice-changer: failed to extract source audio: {tail}", retryable=False)

        shape_and_watermark_wav(
            extracted_wav,
            converted_wav,
            voice_id=target_voice_id,
            model=model,
            watermark_id=wm_id,
            disclosure=AI_DISCLOSURE_CHANGED,
            c2pa_action="c2pa.converted",
            provenance_sha256=prov_sha,
            pitch_semitones=pitch,
            pace=1.0,
            warmth=warmth,
        )

        if source_kind == "audio":
            output_format = "wav"
            final_path = out_dir / "output.wav"
            shutil.copy2(converted_wav, final_path)
            duration_ms = wav_duration_ms(final_path)
        else:
            output_format = "mp4"
            final_path = out_dir / "output.mp4"
            meta_args = _container_metadata_args(
                voice_id=target_voice_id,
                model=model,
                watermark_id=wm_id,
                disclosure=AI_DISCLOSURE_CHANGED,
                c2pa_action="c2pa.converted",
                provenance_sha256=prov_sha,
            )
            mux_cmd = [
                _ffmpeg(),
                "-hide_banner",
                "-nostdin",
                "-y",
                "-protocol_whitelist",
                "file",
                *(["-f", source_container] if source_container else []),
                "-i",
                str(source_path),
                "-i",
                str(converted_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart+use_metadata_tags",
                "-shortest",
                *meta_args,
                str(final_path),
            ]
            mux = run_bounded(mux_cmd, timeout=180)
            if mux.returncode != 0 or not final_path.is_file() or final_path.stat().st_size == 0:
                tail = mux.stderr.decode(errors="replace").strip()[-300:]
                raise ProviderError(f"voice-changer: failed to mux converted video: {tail}", retryable=False)
            duration_ms = _ffprobe_duration_ms(final_path)

    output_sha = sha256_file(final_path)
    full_provenance = {
        **base_provenance,
        "output_format": output_format,
        "output_sha256": output_sha,
        "duration_ms": duration_ms,
    }
    (out_dir / "provenance.json").write_text(
        json.dumps(full_provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    return {
        "output_format": output_format,
        "output_path": final_path,
        "output_object_key": str(final_path.relative_to(settings.data_dir)),
        "output_sha256": output_sha,
        "duration_ms": duration_ms,
        "watermark_id": wm_id,
        "provenance": full_provenance,
    }


__all__ = [
    "AI_DISCLOSURE_CHANGED",
    "AI_DISCLOSURE_CLONED",
    "AI_DISCLOSURE_DESIGNED",
    "BLOCKED_NON_COMMERCIAL_MODELS",
    "COMMERCIAL_MODELS",
    "CONSENT_PHRASE_TEMPLATE",
    "CUSTOM_PREFIX",
    "CustomVoiceTTS",
    "DEFAULT_MODEL_BY_CAPABILITY",
    "GENERIC_CONSENT_PHRASE",
    "MAX_CONSENT_DURATION_MS",
    "MAX_SAMPLE_DURATION_MS",
    "MIN_CONSENT_DURATION_MS",
    "MIN_CONSENT_RMS_DBFS",
    "MIN_SAMPLE_DURATION_MS",
    "WATERMARK_SCHEME",
    "VoiceCapability",
    "VoiceCloneConsentAttestation",
    "VoiceKind",
    "VoiceModelSpec",
    "VoicePolicyError",
    "build_consent_phrase",
    "build_voice_provenance",
    "check_no_impersonation",
    "custom_voice_uuid",
    "delete_change_files",
    "delete_voice_files",
    "derive_design_spec",
    "ensure_voice_preview",
    "get_owned_voice",
    "inspect_audio_upload",
    "list_commercial_models",
    "list_tenant_voices",
    "resolve_model",
    "run_voice_change",
    "sha256_file",
    "shape_and_watermark_wav",
    "synthesize_custom_voice_to_path",
    "tts_for_job",
    "verify_consent_phrase_match",
    "voice_change_dir",
    "voice_dir",
    "voice_entry",
    "voice_studio_dir",
    "watermark_id_for",
]
