"""Commercial-licensed AI music generation engine, model registry, budget/quota enforcement, and storage (VS-10-007).

Every generated track MUST originate from a model in `MUSIC_MODELS` whose license explicitly permits
commercial use of generated audio output (`commercial_use_permitted=True`), recorded in
`docs/licenses/AI_MUSIC_MODELS.md`. Non-commercial open weights (e.g. Meta MusicGen CC-BY-NC-4.0) are
hard-blocked with `CommercialLicenseError` (HTTP 422).

Paid external API calls (fal.ai, Replicate, ElevenLabs) require explicit caller approval (`approve_paid=True`),
configured provider credentials, and operator-configured per-second pricing (`VS_MUSIC_*_USD_PER_SECOND` —
no prices are hard-coded). Paid calls reserve and settle spend in the shared `agent_ledger` via
`video_studio.providers.budget.CostBudget` and check `video_studio.spend.require_spend_capacity`.

The built-in `procedural-music-v1` model is an original deterministic polyphonic stereo WAV synthesizer
written in-repo (zero external weights or copyrighted samples) used for free/offline production and as the
deterministic local stub in tests.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import tempfile
import uuid
import wave
from dataclasses import dataclass
from datetime import datetime, time
from decimal import ROUND_CEILING, Decimal
from math import ceil
from pathlib import Path
from typing import Any, Final, Literal

import httpx
import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio import media_library as ml
from video_studio.config import Settings, get_settings
from video_studio.db import MusicTrack, Tenant, utcnow
from video_studio.objectstore import ObjectStore, from_settings
from video_studio.observability import audit
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import (
    MICROS,
    BudgetCapExceeded,
    CostBudget,
    to_micros_ceil,
)
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient, output_urls
from video_studio.quotas import billing_period_start, next_period_start
from video_studio.spend import TenantSpendCapExceeded, check_unified_cap_in_session
from video_studio.usage import plan_for

MusicProvider = Literal["procedural", "fal", "replicate", "elevenlabs"]
MusicMood = Literal["upbeat", "calm", "cinematic", "energetic", "dark", "ambient", "corporate", "lofi"]
MusicGenre = Literal["electronic", "ambient", "cinematic", "lofi", "acoustic", "pop", "synthwave", "corporate"]

MUSIC_MOODS: Final[tuple[MusicMood, ...]] = (
    "upbeat",
    "calm",
    "cinematic",
    "energetic",
    "dark",
    "ambient",
    "corporate",
    "lofi",
)
MUSIC_GENRES: Final[tuple[MusicGenre, ...]] = (
    "electronic",
    "ambient",
    "cinematic",
    "lofi",
    "acoustic",
    "pop",
    "synthwave",
    "corporate",
)

DEFAULT_MODEL_ID: Final[str] = "procedural-music-v1"
LICENSE_DOC_PATH: Final[str] = "docs/licenses/AI_MUSIC_MODELS.md"
COPYRIGHT_POLICY: Final[str] = "original-only-no-copyrighted-lyrics"
ELEVENLABS_MUSIC_URL: Final[str] = "https://api.elevenlabs.io/v1/music"
MAX_MUSIC_DOWNLOAD_BYTES: Final[int] = 100 * 1024 * 1024  # 100 MiB
PROBE_TIMEOUT_S: Final[int] = 30
CONVERT_TIMEOUT_S: Final[int] = 120
SAMPLE_RATE: Final[int] = 44100
CHANNELS: Final[int] = 2

_SCRUBBED_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")


class MusicGenError(Exception):
    """Base error for AI music generation."""

    status_code: int = 400
    retry_after_s: int | None = None

    def __init__(self, message: str, *, status_code: int | None = None, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if retry_after_s is not None:
            self.retry_after_s = retry_after_s


class CommercialLicenseError(MusicGenError):
    """422 raised when a requested model is non-commercial, blocklisted, or absent from the commercial registry."""

    status_code: int = 422


class MusicValidationError(MusicGenError):
    """422 raised for invalid prompts, copyrighted lyric/cover requests, duration bounds, or missing approval."""

    status_code: int = 422


class MusicQuotaExceededError(MusicGenError):
    """429 raised when monthly track quota or spend budget cap is reached."""

    status_code: int = 429


class MusicProviderUnavailableError(MusicGenError):
    """503 raised when a hosted commercial provider is not configured or temporarily unavailable."""

    status_code: int = 503


class MusicNotFoundError(MusicGenError):
    """404 raised when a track does not exist, belongs to another tenant, or fails integrity verification."""

    status_code: int = 404


class MusicConflictError(MusicGenError):
    """409 raised when an idempotency key is replayed with different request parameters."""

    status_code: int = 409


@dataclass(frozen=True, slots=True)
class MusicModel:
    """Verified commercial-use AI music model entry."""

    id: str
    name: str
    provider: MusicProvider
    upstream_model: str
    commercial_use_permitted: bool
    license_id: str
    license_summary: str
    license_doc: str
    paid: bool
    unit: Literal["free", "second"]
    price_setting_attr: str | None
    price_env_var: str | None
    min_duration_s: int
    max_duration_s: int
    instrumental_only: bool
    supports_seed: bool
    supports_bpm: bool
    description: str


MUSIC_MODELS: Final[tuple[MusicModel, ...]] = (
    MusicModel(
        id="procedural-music-v1",
        name="Procedural Synth v1 (Video Studio Original)",
        provider="procedural",
        upstream_model="video-studio/procedural-music-v1",
        commercial_use_permitted=True,
        license_id="video-studio-original-commercial-royalty-free",
        license_summary=(
            "Original deterministic polyphonic procedural synthesizer written in-repo (zero third-party weights "
            "or copyrighted samples); commercial use permitted, royalty-free."
        ),
        license_doc=LICENSE_DOC_PATH,
        paid=False,
        unit="free",
        price_setting_attr=None,
        price_env_var=None,
        min_duration_s=5,
        max_duration_s=300,
        instrumental_only=True,
        supports_seed=True,
        supports_bpm=True,
        description=(
            "Deterministic stereo 44.1 kHz procedural background music generator with mood/genre chord "
            "progressions, bass pulse, arpeggio melody, and percussion."
        ),
    ),
    MusicModel(
        id="fal-stable-audio-2.5",
        name="Stable Audio 2.5 (via fal.ai Commercial API)",
        provider="fal",
        upstream_model="fal-ai/stable-audio-25/text-to-audio",
        commercial_use_permitted=True,
        license_id="stability-ai-commercial-api-via-fal",
        license_summary=(
            "Stability AI Stable Audio 2.5 served through fal.ai paid commercial API; commercial use of "
            "generated output permitted under paid API terms."
        ),
        license_doc=LICENSE_DOC_PATH,
        paid=True,
        unit="second",
        price_setting_attr="music_fal_usd_per_second",
        price_env_var="VS_MUSIC_FAL_USD_PER_SECOND",
        min_duration_s=5,
        max_duration_s=190,
        instrumental_only=True,
        supports_seed=True,
        supports_bpm=False,
        description="Hosted Stability AI Stable Audio 2.5 instrumental music generation via fal.ai queue API.",
    ),
    MusicModel(
        id="fal-elevenlabs-music",
        name="ElevenLabs Music (via fal.ai Commercial API)",
        provider="fal",
        upstream_model="fal-ai/elevenlabs/music",
        commercial_use_permitted=True,
        license_id="elevenlabs-commercial-music-api-via-fal",
        license_summary=(
            "ElevenLabs Music served through fal.ai paid commercial API; commercial use of original "
            "instrumental output permitted under paid API terms."
        ),
        license_doc=LICENSE_DOC_PATH,
        paid=True,
        unit="second",
        price_setting_attr="music_fal_usd_per_second",
        price_env_var="VS_MUSIC_FAL_USD_PER_SECOND",
        min_duration_s=5,
        max_duration_s=240,
        instrumental_only=True,
        supports_seed=False,
        supports_bpm=False,
        description="Hosted ElevenLabs Music instrumental generation via fal.ai commercial queue API.",
    ),
    MusicModel(
        id="replicate-stable-audio-2.5",
        name="Stable Audio 2.5 (via Replicate Commercial API)",
        provider="replicate",
        upstream_model="stability-ai/stable-audio-2.5",
        commercial_use_permitted=True,
        license_id="stability-ai-commercial-api-via-replicate",
        license_summary=(
            "Stability AI Stable Audio 2.5 served through Replicate paid commercial API; commercial use of "
            "generated output permitted under paid API terms."
        ),
        license_doc=LICENSE_DOC_PATH,
        paid=True,
        unit="second",
        price_setting_attr="music_replicate_usd_per_second",
        price_env_var="VS_MUSIC_REPLICATE_USD_PER_SECOND",
        min_duration_s=5,
        max_duration_s=190,
        instrumental_only=True,
        supports_seed=True,
        supports_bpm=False,
        description="Hosted Stability AI Stable Audio 2.5 instrumental generation via Replicate predictions API.",
    ),
    MusicModel(
        id="elevenlabs-music-v1",
        name="ElevenLabs Music v1 (Paid Commercial API)",
        provider="elevenlabs",
        upstream_model="music_v1",
        commercial_use_permitted=True,
        license_id="elevenlabs-paid-commercial-music-api",
        license_summary=(
            "ElevenLabs Paid Commercial Music API (POST https://api.elevenlabs.io/v1/music); commercial use "
            "of original instrumental output permitted on paid plans."
        ),
        license_doc=LICENSE_DOC_PATH,
        paid=True,
        unit="second",
        price_setting_attr="music_elevenlabs_usd_per_second",
        price_env_var="VS_MUSIC_ELEVENLABS_USD_PER_SECOND",
        min_duration_s=5,
        max_duration_s=240,
        instrumental_only=True,
        supports_seed=False,
        supports_bpm=False,
        description="Direct ElevenLabs Paid Commercial Music API for original instrumental soundtracks.",
    ),
)

MUSIC_MODELS_BY_ID: Final[dict[str, MusicModel]] = {m.id: m for m in MUSIC_MODELS}

# Non-commercial or commercially-restricted open weights that are explicitly refused with a clear rationale.
BLOCKED_NON_COMMERCIAL_MODELS: Final[dict[str, str]] = {
    "musicgen": (
        "Meta MusicGen weights are licensed CC-BY-NC-4.0 (non-commercial); commercial output use is prohibited."
    ),
    "facebook/musicgen": (
        "Meta MusicGen weights are licensed CC-BY-NC-4.0 (non-commercial); commercial output use is prohibited."
    ),
    "meta/musicgen": (
        "Meta MusicGen weights are licensed CC-BY-NC-4.0 (non-commercial); commercial output use is prohibited."
    ),
    "audiocraft/musicgen": (
        "Meta AudioCraft/MusicGen weights are CC-BY-NC-4.0 (non-commercial); commercial output use is prohibited."
    ),
    "riffusion-nc": "Riffusion NC weights carry non-commercial restrictions; commercial output use is prohibited.",
    "riffusion/cc-by-nc": "Riffusion CC-BY-NC weights prohibit commercial output use.",
    "stable-audio-open-1.0": (
        "Stable Audio Open 1.0 weights use the Stability AI Community License (revenue-capped, not unrestricted "
        "commercial); use a paid commercial Stable Audio 2.5 API model instead."
    ),
    "stabilityai/stable-audio-open-1.0": (
        "Stable Audio Open 1.0 weights use the Stability AI Community License (revenue-capped, not unrestricted "
        "commercial); use a paid commercial Stable Audio 2.5 API model instead."
    ),
}

_COPYRIGHT_REJECT_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(
            r"\b(?:copyrighted\s+(?:song|lyrics|music|track)|sing\s+the\s+lyrics|with\s+lyrics\s+(?:from|of))\b", re.I
        ),
        "copyrighted lyrics or copyrighted songs are not permitted; request original instrumental music only",
    ),
    (
        re.compile(
            r"\b(?:cover\s+of|karaoke\s+(?:of|version|backing\s+track\s+of)|recreate\s+the\s+song|exact\s+melody\s+of)\b",
            re.I,
        ),
        (
            "covers, karaoke reproductions, and exact melodies of existing songs are not permitted; "
            "request original music only"
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class MusicPlanLimit:
    plan_name: Literal["free", "pro", "business"]
    max_duration_s: int
    max_stored_tracks: int


MUSIC_PLAN_LIMITS: Final[dict[str, MusicPlanLimit]] = {
    "free": MusicPlanLimit(plan_name="free", max_duration_s=30, max_stored_tracks=50),
    "pro": MusicPlanLimit(plan_name="pro", max_duration_s=120, max_stored_tracks=500),
    "business": MusicPlanLimit(plan_name="business", max_duration_s=300, max_stored_tracks=5000),
}


def plan_limit_for(plan_name: str) -> MusicPlanLimit:
    return MUSIC_PLAN_LIMITS.get(plan_name.lower(), MUSIC_PLAN_LIMITS["free"])


def monthly_music_tracks_limit(settings: Settings, plan_name: str) -> int:
    budgets = {
        "free": settings.music_tracks_free_monthly,
        "pro": settings.music_tracks_pro_monthly,
        "business": settings.music_tracks_business_monthly,
    }
    return budgets.get(plan_name.lower(), settings.music_tracks_free_monthly)


def resolve_music_model(model_id: str | None) -> MusicModel:
    """Resolve `model_id` strictly against the verified commercial-use registry; reject non-commercial models."""
    raw = (model_id or DEFAULT_MODEL_ID).strip()
    if not raw:
        raw = DEFAULT_MODEL_ID
    lowered = raw.lower()
    for blocked_key, reason in BLOCKED_NON_COMMERCIAL_MODELS.items():
        if lowered == blocked_key or lowered.startswith(blocked_key + "-") or lowered.startswith(blocked_key + ":"):
            raise CommercialLicenseError(f"model {raw!r} is rejected: {reason}")
    if "musicgen" in lowered or "cc-by-nc" in lowered or "non-commercial" in lowered:
        raise CommercialLicenseError(
            f"model {raw!r} is rejected: non-commercial music models (e.g. MusicGen CC-BY-NC-4.0) are prohibited; "
            f"see {LICENSE_DOC_PATH}"
        )
    model = MUSIC_MODELS_BY_ID.get(raw)
    if model is None:
        allowed = ", ".join(m.id for m in MUSIC_MODELS)
        raise CommercialLicenseError(
            f"unknown or unverified music model {raw!r}; only commercial-use models are permitted ({allowed})"
        )
    if not model.commercial_use_permitted:
        raise CommercialLicenseError(f"model {model.id!r} does not permit commercial use of generated output")
    return model


def validate_music_prompt(prompt: str, *, instrumental: bool = True) -> str:
    """Validate prompt text and enforce original instrumental-only policy (no copyrighted lyrics/covers)."""
    if not instrumental:
        raise MusicValidationError(
            "only original instrumental music generation is supported (instrumental=true; no copyrighted lyrics)"
        )
    cleaned = " ".join((prompt or "").strip().split())
    if len(cleaned) < 3:
        raise MusicValidationError("prompt must be at least 3 characters")
    if len(cleaned) > 600:
        raise MusicValidationError("prompt must be at most 600 characters")
    for pattern, reason in _COPYRIGHT_REJECT_PATTERNS:
        if pattern.search(cleaned):
            raise MusicValidationError(reason)
    return cleaned


def is_model_configured(settings: Settings, model: MusicModel) -> tuple[bool, str | None]:
    """Return `(configured, reason)` indicating whether credentials exist to invoke `model` on this server."""
    if model.provider == "procedural":
        return True, None
    if model.provider == "fal":
        if settings.fal_api_key:
            return True, None
        return False, "VS_FAL_API_KEY is not configured on this server"
    if model.provider == "replicate":
        if settings.replicate_api_token:
            return True, None
        return False, "VS_REPLICATE_API_TOKEN is not configured on this server"
    if model.provider == "elevenlabs":
        if settings.elevenlabs_api_key:
            return True, None
        return False, "VS_ELEVENLABS_API_KEY is not configured on this server"
    return False, f"unsupported music provider {model.provider!r}"


def model_unit_price_usd(settings: Settings, model: MusicModel) -> tuple[float | None, str | None]:
    """Resolve per-second USD price strictly from server Settings (never hard-coded)."""
    if not model.paid:
        return 0.0, None
    assert model.price_setting_attr is not None and model.price_env_var is not None
    rate = getattr(settings, model.price_setting_attr, None)
    if rate is None:
        return None, f"unit price not configured for {model.id}; set {model.price_env_var}"
    return float(rate), None


def estimate_music_cost(
    settings: Settings, model: MusicModel, duration_s: int
) -> tuple[float | None, float | None, str | None]:
    """Return `(estimated_usd, unit_price_usd, price_reason)` computed from operator config."""
    unit_price, reason = model_unit_price_usd(settings, model)
    if unit_price is None:
        return None, None, reason
    if not model.paid or unit_price == 0.0:
        return 0.0, 0.0, None
    exact = Decimal(str(unit_price)) * Decimal(int(duration_s))
    micros = int((exact * MICROS).to_integral_value(rounding=ROUND_CEILING))
    return round(micros / MICROS, 6), unit_price, None


def serialize_model(settings: Settings, model: MusicModel) -> dict[str, Any]:
    configured, config_reason = is_model_configured(settings, model)
    unit_price, price_reason = model_unit_price_usd(settings, model)
    return {
        "id": model.id,
        "name": model.name,
        "provider": model.provider,
        "upstream_model": model.upstream_model,
        "commercial_use_permitted": model.commercial_use_permitted,
        "license_id": model.license_id,
        "license_summary": model.license_summary,
        "license_doc": model.license_doc,
        "paid": model.paid,
        "unit": model.unit,
        "unit_price_usd": unit_price,
        "price_env_var": model.price_env_var,
        "price_reason": price_reason,
        "configured": configured,
        "config_reason": config_reason,
        "min_duration_s": model.min_duration_s,
        "max_duration_s": model.max_duration_s,
        "instrumental_only": model.instrumental_only,
        "supports_seed": model.supports_seed,
        "supports_bpm": model.supports_bpm,
        "description": model.description,
    }


def list_commercial_models(settings: Settings) -> list[dict[str, Any]]:
    return [serialize_model(settings, m) for m in MUSIC_MODELS]


# ---------------------------------------------------------------------------
# Deterministic polyphonic procedural music synthesizer (free / local / stub)
# ---------------------------------------------------------------------------

_MOOD_BPM_DEFAULT: Final[dict[str, int]] = {
    "upbeat": 122,
    "calm": 84,
    "cinematic": 96,
    "energetic": 132,
    "dark": 92,
    "ambient": 74,
    "corporate": 116,
    "lofi": 82,
}

# MIDI note chords (root, 3rd, 5th, 7th/octave) for a 4-bar progression per mood.
_MOOD_PROGRESSIONS: Final[dict[str, tuple[tuple[int, ...], ...]]] = {
    "upbeat": ((60, 64, 67, 72), (67, 71, 74, 79), (69, 72, 76, 81), (65, 69, 72, 77)),  # C - G - Am - F
    "calm": ((60, 64, 67, 71), (65, 69, 72, 76), (62, 65, 69, 72), (67, 71, 74, 77)),  # Cmaj7 - Fmaj7 - Dm7 - G7
    "cinematic": ((57, 60, 64, 69), (53, 57, 60, 65), (60, 64, 67, 72), (55, 59, 62, 67)),  # Am - F - C - G
    "energetic": ((62, 66, 69, 74), (69, 73, 76, 81), (71, 74, 78, 83), (67, 71, 74, 79)),  # D - A - Bm - G
    "dark": ((57, 60, 64, 67), (56, 60, 63, 68), (55, 58, 62, 67), (52, 56, 59, 64)),  # Am7 - Ab - Gm - E
    "ambient": ((60, 67, 71, 74), (65, 72, 76, 79), (69, 76, 79, 83), (67, 74, 76, 79)),  # open 9th pads
    "corporate": ((60, 64, 67, 72), (65, 69, 72, 77), (69, 72, 76, 81), (67, 71, 74, 79)),  # C - F - Am - G
    "lofi": ((62, 65, 69, 72), (67, 71, 74, 77), (60, 64, 67, 71), (69, 72, 76, 79)),  # ii7 - V7 - Imaj7 - vi7
}


def _midi_to_hz(note: int) -> float:
    return 440.0 * (2.0 ** ((note - 69) / 12.0))


def deterministic_seed(prompt: str, mood: str, genre: str, bpm: int, duration_s: int, seed: int | None) -> int:
    if seed is not None:
        return int(seed)
    canonical = json.dumps(
        {"prompt": prompt, "mood": mood, "genre": genre, "bpm": bpm, "duration_s": duration_s},
        sort_keys=True,
    )
    return int.from_bytes(hashlib.sha256(canonical.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF


def resolve_bpm(mood: str, bpm: int | None) -> int:
    if bpm is not None:
        if not 60 <= int(bpm) <= 200:
            raise MusicValidationError("bpm must be between 60 and 200")
        return int(bpm)
    return _MOOD_BPM_DEFAULT.get(mood, 116)


def synthesize_procedural_music(
    dest_wav: Path,
    *,
    prompt: str,
    duration_s: int,
    mood: str = "upbeat",
    genre: str = "electronic",
    bpm: int | None = None,
    seed: int | None = None,
    sample_rate: int = SAMPLE_RATE,
) -> tuple[int, int]:
    """Synthesize a deterministic stereo 16-bit PCM WAV soundtrack (`(resolved_bpm, resolved_seed)`).

    Produces multi-layered harmonic pad, bass pulse, seeded melodic arpeggio, and gentle rhythmic
    percussion normalized to -3 dBFS with smooth fade-in and fade-out.
    """
    resolved_bpm = resolve_bpm(mood, bpm)
    resolved_seed = deterministic_seed(prompt, mood, genre, resolved_bpm, duration_s, seed)
    rng = np.random.default_rng(resolved_seed)

    total_samples = int(round(duration_s * sample_rate))
    t = np.arange(total_samples, dtype=np.float64) / float(sample_rate)

    beat_s = 60.0 / float(resolved_bpm)
    bar_s = beat_s * 4.0
    progression = _MOOD_PROGRESSIONS.get(mood, _MOOD_PROGRESSIONS["upbeat"])
    transpose = int(rng.choice([-3, -2, 0, 2, 3, 5]))
    chords = [tuple(n + transpose for n in chord) for chord in progression]

    # Genre timbral weights
    pad_gain = 0.28 if genre in ("ambient", "cinematic", "lofi") else 0.22
    bass_gain = 0.30 if genre in ("electronic", "synthwave", "pop", "corporate") else 0.20
    arp_gain = 0.22 if genre in ("electronic", "synthwave", "corporate", "pop") else 0.16
    perc_gain = 0.06 if genre == "ambient" else (0.14 if genre in ("calm", "lofi", "acoustic") else 0.20)

    left = np.zeros(total_samples, dtype=np.float64)
    right = np.zeros(total_samples, dtype=np.float64)

    bar_indices = (np.floor(t / bar_s).astype(np.int64)) % len(chords)
    bar_phase = (t % bar_s) / bar_s
    # Smooth chord envelope per bar so chord transitions never click.
    chord_env = np.minimum(1.0, bar_phase / 0.04) * np.minimum(1.0, (1.0 - bar_phase) / 0.06)

    for idx, chord in enumerate(chords):
        mask = bar_indices == idx
        if not np.any(mask):
            continue
        tm = t[mask]
        env = chord_env[mask]
        pad_l = np.zeros_like(tm)
        pad_r = np.zeros_like(tm)
        for j, note in enumerate(chord):
            hz = _midi_to_hz(note)
            detune = 1.0 + (0.0025 if j % 2 == 0 else -0.0025)
            wave_l = np.sin(2.0 * math.pi * hz * tm) + 0.25 * np.sin(4.0 * math.pi * hz * tm)
            wave_r = np.sin(2.0 * math.pi * hz * detune * tm + 0.2) + 0.25 * np.sin(4.0 * math.pi * hz * tm + 0.1)
            pad_l += wave_l / len(chord)
            pad_r += wave_r / len(chord)
        left[mask] += pad_gain * env * pad_l
        right[mask] += pad_gain * env * pad_r

        # Bass root one octave below
        bass_hz = _midi_to_hz(chord[0] - 12)
        beat_pos = (tm % beat_s) / beat_s
        bass_env = np.exp(-3.5 * beat_pos) * np.minimum(1.0, beat_pos / 0.02)
        bass_sig = np.sin(2.0 * math.pi * bass_hz * tm) + 0.35 * np.sin(4.0 * math.pi * bass_hz * tm)
        left[mask] += bass_gain * bass_env * bass_sig
        right[mask] += bass_gain * bass_env * bass_sig

        # Melodic eighth-note arpeggio
        step_s = beat_s / 2.0
        step_idx = np.floor(tm / step_s).astype(np.int64)
        step_pos = (tm % step_s) / step_s
        arp_pattern = rng.permutation(len(chord))
        arp_env = np.exp(-5.0 * step_pos) * np.minimum(1.0, step_pos / 0.015)
        for s_offset in range(len(chord)):
            smask = (step_idx % len(chord)) == s_offset
            if not np.any(smask):
                continue
            note_hz = _midi_to_hz(chord[int(arp_pattern[s_offset])] + 12)
            tone = np.sin(2.0 * math.pi * note_hz * tm[smask]) + 0.18 * np.sin(6.0 * math.pi * note_hz * tm[smask])
            pan = 0.35 + 0.30 * (s_offset / max(1, len(chord) - 1))
            left_idx = np.flatnonzero(mask)[smask]
            left[left_idx] += arp_gain * (1.0 - pan * 0.5) * arp_env[smask] * tone
            right[left_idx] += arp_gain * (0.5 + pan * 0.5) * arp_env[smask] * tone

    # Soft kick on beats 1 & 3, subtle filtered noise hat on offbeats
    beat_num = np.floor(t / beat_s).astype(np.int64)
    beat_pos_all = (t % beat_s) / beat_s
    kick_mask = (beat_num % 2) == 0
    kick_env = np.where(kick_mask, np.exp(-16.0 * beat_pos_all), 0.0)
    kick_phase = 2.0 * math.pi * (55.0 * beat_pos_all + 95.0 * (1.0 - np.exp(-18.0 * beat_pos_all)) / 18.0)
    kick = np.sin(kick_phase) * kick_env

    half_pos = ((t + beat_s / 2.0) % beat_s) / beat_s
    hat_env = np.exp(-32.0 * half_pos)
    noise = rng.uniform(-1.0, 1.0, size=total_samples)
    # High-pass first difference for crisp soft hat
    hat = np.diff(noise, prepend=0.0) * 0.25 * hat_env

    left += perc_gain * (kick + 0.55 * hat)
    right += perc_gain * (kick + 0.45 * hat)

    # Smooth fade-in (0.3s) and fade-out (0.8s)
    fade_in_n = min(total_samples // 4, int(0.3 * sample_rate))
    fade_out_n = min(total_samples // 3, int(0.8 * sample_rate))
    if fade_in_n > 0:
        ramp = np.linspace(0.0, 1.0, fade_in_n, dtype=np.float64)
        left[:fade_in_n] *= ramp
        right[:fade_in_n] *= ramp
    if fade_out_n > 0:
        ramp = np.linspace(1.0, 0.0, fade_out_n, dtype=np.float64)
        left[-fade_out_n:] *= ramp
        right[-fade_out_n:] *= ramp

    # Peak normalize to -3 dBFS (~0.707)
    peak = float(max(np.max(np.abs(left)), np.max(np.abs(right)), 1e-9))
    scale = 0.707 / peak
    left_i16 = np.clip(np.round(left * scale * 32767.0), -32768, 32767).astype("<i2")
    right_i16 = np.clip(np.round(right * scale * 32767.0), -32768, 32767).astype("<i2")
    interleaved = np.empty(total_samples * 2, dtype="<i2")
    interleaved[0::2] = left_i16
    interleaved[1::2] = right_i16

    dest_wav.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=".music-synth-", suffix=".wav", dir=dest_wav.parent)
    tmp_path = Path(tmp_raw)
    try:
        os.close(fd)
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(interleaved.tobytes())
        os.replace(tmp_path, dest_wav)
    finally:
        tmp_path.unlink(missing_ok=True)
    return resolved_bpm, resolved_seed


# ---------------------------------------------------------------------------
# Subprocess probing / audio normalization (strictly via video_studio.proc.run_bounded)
# ---------------------------------------------------------------------------


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _SCRUBBED_ENV_KEYS if k in os.environ}


def probe_audio(path: Path) -> dict[str, Any]:
    """Probe an audio file via `ffprobe` in a bounded subprocess and verify an audible stream exists."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        res = run_bounded(
            cmd,
            timeout=PROBE_TIMEOUT_S,
            max_stdout_bytes=2 * 1024 * 1024,
            max_stderr_bytes=512 * 1024,
            env=_scrubbed_env(),
            text=True,
        )
    except (FileNotFoundError, OutputLimitExceeded, TimeoutError, Exception) as exc:
        raise MusicGenError(f"failed to probe generated audio: {exc}", status_code=500) from exc
    if res.returncode != 0:
        raise MusicGenError(f"ffprobe rejected generated audio: {res.stderr.strip()[:200]}", status_code=502)
    try:
        info = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise MusicGenError("ffprobe returned invalid JSON", status_code=502) from exc
    streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        raise MusicGenError("generated file contains no audio stream", status_code=502)
    a0 = streams[0]
    dur_raw = a0.get("duration") or (info.get("format") or {}).get("duration")
    try:
        duration_ms = max(1, int(round(float(dur_raw) * 1000.0)))
    except (TypeError, ValueError):
        duration_ms = 0
    if duration_ms < 500:
        raise MusicGenError("generated audio stream is shorter than 0.5 seconds", status_code=502)
    return {
        "duration_ms": duration_ms,
        "sample_rate": int(a0.get("sample_rate") or SAMPLE_RATE),
        "channels": int(a0.get("channels") or CHANNELS),
        "audio_codec": str(a0.get("codec_name") or "pcm_s16le"),
        "format_name": str((info.get("format") or {}).get("format_name") or "wav"),
    }


def transcode_to_wav(src: Path, dst: Path) -> None:
    """Convert any valid provider audio file to canonical stereo 44.1 kHz 16-bit PCM WAV using `run_bounded`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        str(CHANNELS),
        str(dst),
    ]
    try:
        res = run_bounded(
            cmd,
            timeout=CONVERT_TIMEOUT_S,
            max_stdout_bytes=512 * 1024,
            max_stderr_bytes=512 * 1024,
            env=_scrubbed_env(),
            text=True,
        )
    except Exception as exc:
        raise MusicGenError(f"ffmpeg failed converting provider audio: {exc}", status_code=502) from exc
    if res.returncode != 0 or not dst.is_file() or dst.stat().st_size < 44:
        raise MusicGenError(f"ffmpeg could not decode provider audio: {res.stderr.strip()[:200]}", status_code=502)


# ---------------------------------------------------------------------------
# Storage & integrity helpers (strict tenant isolation + SHA-256 verification)
# ---------------------------------------------------------------------------


def _object_store(settings: Settings) -> ObjectStore | None:
    if settings.storage_backend == "s3":
        return from_settings(settings)
    return None


def music_object_key(tenant_id: uuid.UUID, track_id: uuid.UUID, ext: str = "wav") -> str:
    clean_ext = re.sub(r"[^a-z0-9]", "", ext.lower()) or "wav"
    return f"tenants/{tenant_id}/music/{track_id}/track.{clean_ext}"


def local_track_path(data_dir: Path, object_key: str) -> Path:
    root = Path(data_dir).resolve()
    candidate = (root / object_key).resolve()
    if not candidate.is_relative_to(root):
        raise MusicNotFoundError("music track not found")
    return candidate


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def persist_track_bytes(
    settings: Settings,
    tenant_id: uuid.UUID,
    track_id: uuid.UUID,
    src_wav: Path,
) -> tuple[str, int, str]:
    """Store verified WAV under tenant-scoped key (local + ObjectStore when enabled). Returns `(key, size, sha256)`."""
    key = music_object_key(tenant_id, track_id, "wav")
    dest = local_track_path(settings.data_dir, key)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=".music-store-", suffix=".wav", dir=dest.parent)
    tmp_path = Path(tmp_raw)
    try:
        os.close(fd)
        shutil.copyfile(src_wav, tmp_path)
        size = tmp_path.stat().st_size
        digest = _sha256_file(tmp_path)
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)

    store = _object_store(settings)
    if store is not None:
        store.put(key, dest, content_type="audio/wav")
    return key, size, digest


def resolve_verified_track_file(settings: Settings, track: MusicTrack) -> Path:
    """Return local path for `track`, recovering from ObjectStore if cold, after verifying size & SHA-256."""
    path = local_track_path(settings.data_dir, track.object_key)
    if path.is_symlink():
        raise MusicNotFoundError("music track not found")
    if not path.is_file():
        store = _object_store(settings)
        if store is None or not store.exists(track.object_key):
            raise MusicNotFoundError("music track not found")
        path.parent.mkdir(parents=True, exist_ok=True)
        store.get(track.object_key, path)
    if not path.is_file() or path.is_symlink():
        raise MusicNotFoundError("music track not found")
    if path.stat().st_size != track.size_bytes or _sha256_file(path) != track.sha256:
        raise MusicNotFoundError("music track not found")
    return path


def delete_track_storage(settings: Settings, track: MusicTrack) -> None:
    path = local_track_path(settings.data_dir, track.object_key)
    path.unlink(missing_ok=True)
    try:
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()
    except OSError:
        pass
    store = _object_store(settings)
    if store is not None:
        store.delete(track.object_key)


# ---------------------------------------------------------------------------
# Hosted commercial provider execution (mockable in tests; never live in tests)
# ---------------------------------------------------------------------------


def _extract_audio_url(payload: Any) -> str | None:
    if isinstance(payload, str) and payload.startswith("https://"):
        return payload
    if isinstance(payload, dict):
        for key in ("audio_file", "audio", "music", "output", "url"):
            val = payload.get(key)
            if isinstance(val, str) and val.startswith("https://"):
                return val
            if isinstance(val, dict) and isinstance(val.get("url"), str) and val["url"].startswith("https://"):
                return val["url"]
    if isinstance(payload, list):
        for item in payload:
            found = _extract_audio_url(item)
            if found:
                return found
    return None


def _run_fal_music(
    model: MusicModel,
    *,
    prompt: str,
    duration_s: int,
    seed: int | None,
    out_wav: Path,
    settings: Settings,
    fal_client: FalClient | None = None,
    on_submitted: Any = None,
) -> str | None:
    if fal_client is None and not settings.fal_api_key:
        raise MusicProviderUnavailableError("VS_FAL_API_KEY is not configured for hosted fal.ai music generation")
    owns = fal_client is None
    client = fal_client or FalClient(settings.fal_api_key)
    payload: dict[str, Any] = {"prompt": prompt, "seconds_total": duration_s}
    if model.id == "fal-elevenlabs-music":
        payload = {"prompt": prompt, "music_length_ms": duration_s * 1000, "force_instrumental": True}
    elif seed is not None:
        payload["seed"] = seed
    provider_req_id: str | None = None

    def _capture_submit(sub: dict[str, Any]) -> None:
        nonlocal provider_req_id
        rid = sub.get("request_id")
        if isinstance(rid, str):
            provider_req_id = rid
        if on_submitted is not None:
            on_submitted(rid)

    try:
        result = client.run(model.upstream_model, payload, on_submitted=_capture_submit)
        url = _extract_audio_url(result)
        if not url:
            raise ProviderError(f"{model.id}: fal.ai response missing audio URL", retryable=False)
        with tempfile.TemporaryDirectory(prefix="vs-music-fal-") as scratch:
            raw_dest = Path(scratch) / "raw.audio"
            client.download(url, raw_dest, MAX_MUSIC_DOWNLOAD_BYTES)
            transcode_to_wav(raw_dest, out_wav)
    finally:
        if owns:
            client.close()
    return provider_req_id


def _run_replicate_music(
    model: MusicModel,
    *,
    prompt: str,
    duration_s: int,
    seed: int | None,
    out_wav: Path,
    settings: Settings,
    replicate_client: ReplicateClient | None = None,
    on_submitted: Any = None,
) -> str | None:
    if replicate_client is None and not settings.replicate_api_token:
        raise MusicProviderUnavailableError(
            "VS_REPLICATE_API_TOKEN is not configured for hosted Replicate music generation"
        )
    owns = replicate_client is None
    client = replicate_client or ReplicateClient(settings.replicate_api_token, timeout_s=settings.replicate_timeout_s)
    inputs: dict[str, Any] = {"prompt": prompt, "duration": duration_s}
    if seed is not None:
        inputs["seed"] = seed
    provider_req_id: str | None = None

    def _capture_submit(pred: dict[str, Any]) -> None:
        nonlocal provider_req_id
        pid = pred.get("id")
        if isinstance(pid, str):
            provider_req_id = pid
        if on_submitted is not None:
            on_submitted(pid)

    try:
        output = client.run(model.upstream_model, inputs, on_prediction_created=_capture_submit)
        urls = output_urls(output)
        if not urls:
            raise ProviderError(f"{model.id}: Replicate response missing audio URL", retryable=False)
        with tempfile.TemporaryDirectory(prefix="vs-music-rep-") as scratch:
            raw_dest = Path(scratch) / "raw.audio"
            client.download(urls[0], raw_dest, MAX_MUSIC_DOWNLOAD_BYTES)
            transcode_to_wav(raw_dest, out_wav)
    finally:
        if owns:
            client.close()
    return provider_req_id


def _run_elevenlabs_music(
    model: MusicModel,
    *,
    prompt: str,
    duration_s: int,
    out_wav: Path,
    settings: Settings,
    http_client: httpx.Client | None = None,
    on_submitted: Any = None,
) -> str | None:
    if http_client is None and not settings.elevenlabs_api_key:
        raise MusicProviderUnavailableError(
            "VS_ELEVENLABS_API_KEY is not configured for hosted ElevenLabs music generation"
        )
    netguard.require_public_https(ELEVENLABS_MUSIC_URL)
    owns = http_client is None
    client = http_client or httpx.Client(timeout=httpx.Timeout(180.0, connect=10.0))
    headers = {
        "xi-api-key": settings.elevenlabs_api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    body = {
        "prompt": prompt,
        "music_length_ms": duration_s * 1000,
        "model_id": model.upstream_model,
        "force_instrumental": True,
    }
    try:
        resp = client.post(ELEVENLABS_MUSIC_URL, headers=headers, json=body)
        if resp.status_code in (400, 401, 402, 403, 422):
            raise ProviderError(f"ElevenLabs music refused request with HTTP {resp.status_code}", retryable=False)
        if resp.status_code >= 500 or resp.status_code == 429:
            raise ProviderError(f"ElevenLabs music failed with HTTP {resp.status_code}", retryable=True)
        req_id = resp.headers.get("request-id") or resp.headers.get("x-request-id")
        if on_submitted is not None and req_id:
            on_submitted(req_id)
        if len(resp.content) > MAX_MUSIC_DOWNLOAD_BYTES:
            raise ProviderError("ElevenLabs music audio exceeds download cap", retryable=False)
        with tempfile.TemporaryDirectory(prefix="vs-music-el-") as scratch:
            raw_dest = Path(scratch) / "raw.audio"
            raw_dest.write_bytes(resp.content)
            transcode_to_wav(raw_dest, out_wav)
        return req_id
    except httpx.HTTPError as exc:
        raise ProviderError(f"ElevenLabs music transport error: {exc}", retryable=True) from exc
    finally:
        if owns:
            client.close()


# ---------------------------------------------------------------------------
# Quota, estimate, generation, library save, and CRUD orchestration
# ---------------------------------------------------------------------------


def tenant_monthly_tracks_used(db: Session, tenant: Tenant, now: datetime) -> tuple[int, int, int]:
    """Return `(used_count, monthly_limit, retry_after_s_if_exhausted)` for `tenant` in the current billing period."""
    settings = get_settings()
    anchor = tenant.created_at.day
    start = billing_period_start(now, anchor)
    period_start = datetime.combine(start, time.min, tzinfo=now.tzinfo)
    used = int(
        db.scalar(
            select(func.count())
            .select_from(MusicTrack)
            .where(MusicTrack.tenant_id == tenant.id, MusicTrack.created_at >= period_start)
        )
        or 0
    )
    limit = monthly_music_tracks_limit(settings, plan_for(tenant).name)
    reset = datetime.combine(next_period_start(start, anchor), time.min, tzinfo=now.tzinfo)
    retry_after = max(1, ceil((reset - now).total_seconds()))
    return used, limit, retry_after


def compute_estimate(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    prompt: str,
    model_id: str | None = None,
    duration_s: int = 15,
    mood: str = "upbeat",
    genre: str = "electronic",
    bpm: int | None = None,
    instrumental: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate inputs and compute a dry-run cost + quota estimate using the tenant's own plan and usage."""
    cur = now or utcnow()
    model = resolve_music_model(model_id)
    cleaned_prompt = validate_music_prompt(prompt, instrumental=instrumental)
    if mood not in MUSIC_MOODS:
        raise MusicValidationError(f"unsupported mood {mood!r}; choose one of {', '.join(MUSIC_MOODS)}")
    if genre not in MUSIC_GENRES:
        raise MusicValidationError(f"unsupported genre {genre!r}; choose one of {', '.join(MUSIC_GENRES)}")
    resolved_bpm = resolve_bpm(mood, bpm)

    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise MusicNotFoundError("tenant not found")
    plan_name = plan_for(tenant).name
    limits = plan_limit_for(plan_name)
    max_dur = min(model.max_duration_s, limits.max_duration_s)
    if duration_s < model.min_duration_s or duration_s > max_dur:
        raise MusicValidationError(
            f"duration_s must be between {model.min_duration_s} and {max_dur} seconds for plan '{plan_name}' "
            f"and model '{model.id}'"
        )

    used, monthly_limit, _ = tenant_monthly_tracks_used(db, tenant, cur)
    estimated_usd, unit_price_usd, price_reason = estimate_music_cost(settings, model, duration_s)
    configured, config_reason = is_model_configured(settings, model)

    return {
        "model_id": model.id,
        "provider": model.provider,
        "upstream_model": model.upstream_model,
        "commercial_use_permitted": model.commercial_use_permitted,
        "license_id": model.license_id,
        "license_summary": model.license_summary,
        "license_doc": model.license_doc,
        "prompt": cleaned_prompt,
        "mood": mood,
        "genre": genre,
        "bpm": resolved_bpm,
        "duration_s": duration_s,
        "instrumental": True,
        "paid": model.paid,
        "requires_approval": model.paid,
        "configured": configured,
        "config_reason": config_reason,
        "unit_price_usd": unit_price_usd,
        "estimated_usd": estimated_usd,
        "price_reason": price_reason,
        "max_usd_per_track": settings.music_max_usd_per_track,
        "plan": plan_name,
        "monthly_tracks_used": used,
        "monthly_tracks_limit": monthly_limit,
        "remaining_tracks": max(0, monthly_limit - used),
    }


def _request_fingerprint(
    *,
    prompt: str,
    title: str | None,
    model_id: str,
    duration_s: int,
    mood: str,
    genre: str,
    bpm: int,
    seed: int | None,
    instrumental: bool,
) -> str:
    payload = json.dumps(
        {
            "prompt": prompt,
            "title": title,
            "model_id": model_id,
            "duration_s": duration_s,
            "mood": mood,
            "genre": genre,
            "bpm": bpm,
            "seed": seed,
            "instrumental": instrumental,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def save_track_to_media_library(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    track: MusicTrack,
) -> tuple[MusicTrack, dict[str, Any]]:
    """Register `track` in the Tenant Media Library (idempotent) so any job can reference its `media_id`."""
    if track.media_id is not None:
        try:
            existing = ml.get_media_item(settings.data_dir, tenant_id, track.media_id)
            return track, existing.to_dict()
        except ml.MediaLibraryError:
            pass

    wav_path = resolve_verified_track_file(settings, track)
    tenant = db.get(Tenant, tenant_id)
    plan_name = plan_for(tenant).name if tenant is not None else "free"
    attestation = ml.RightsAttestation(
        rights_attested=True,
        attested_by=f"ai-music-model:{track.model_id}",
        attested_at=utcnow(),
        license_basis="cleared-commercial-license",
        attribution=f"{track.model_id} ({track.license_id})",
    )
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", track.title.lower()).strip("-")[:48] or "ai-music"
    try:
        item = ml.upload_library_media(
            settings.data_dir,
            tenant_id=tenant_id,
            category="music",
            filename=f"{safe_slug}.wav",
            data=wav_path,
            attestation=attestation,
            plan_name=plan_name,
            tags=["ai-music", track.mood, track.genre, track.model_id],
            object_store=_object_store(settings),
        )
    except ml.MediaLibraryError as exc:
        raise MusicGenError(str(exc), status_code=exc.status_code) from exc

    track.media_id = item.media_id
    db.add(track)
    db.commit()
    db.refresh(track)
    return track, item.to_dict()


def generate_music_track(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    prompt: str,
    title: str | None = None,
    model_id: str | None = None,
    duration_s: int = 15,
    mood: str = "upbeat",
    genre: str = "electronic",
    bpm: int | None = None,
    seed: int | None = None,
    instrumental: bool = True,
    approve_paid: bool = False,
    save_to_library: bool = True,
    idempotency_key: str | None = None,
    fal_client: FalClient | None = None,
    replicate_client: ReplicateClient | None = None,
    http_client: httpx.Client | None = None,
    session_factory: Any = None,
    now: datetime | None = None,
) -> MusicTrack:
    """Generate, verify, store, and record a commercial-licensed AI music track for `tenant_id`."""
    cur = now or utcnow()
    model = resolve_music_model(model_id)
    cleaned_prompt = validate_music_prompt(prompt, instrumental=instrumental)
    if mood not in MUSIC_MOODS:
        raise MusicValidationError(f"unsupported mood {mood!r}; choose one of {', '.join(MUSIC_MOODS)}")
    if genre not in MUSIC_GENRES:
        raise MusicValidationError(f"unsupported genre {genre!r}; choose one of {', '.join(MUSIC_GENRES)}")
    resolved_bpm = resolve_bpm(mood, bpm)
    clean_title = (title or "").strip()[:200] or cleaned_prompt[:80]

    idem_key: str | None = None
    if idempotency_key is not None and idempotency_key.strip():
        idem_key = idempotency_key.strip()
        if len(idem_key) > 128:
            raise MusicValidationError("Idempotency-Key must be at most 128 characters")
    fingerprint = _request_fingerprint(
        prompt=cleaned_prompt,
        title=clean_title,
        model_id=model.id,
        duration_s=duration_s,
        mood=mood,
        genre=genre,
        bpm=resolved_bpm,
        seed=seed,
        instrumental=instrumental,
    )

    # Lock tenant row for atomic idempotency + quota checks.
    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one_or_none()
    if tenant is None:
        db.rollback()
        raise MusicNotFoundError("tenant not found")

    if idem_key is not None:
        existing = db.execute(
            select(MusicTrack).where(MusicTrack.tenant_id == tenant_id, MusicTrack.idempotency_key == idem_key)
        ).scalar_one_or_none()
        if existing is not None:
            if existing.request_sha256 and existing.request_sha256 != fingerprint:
                db.rollback()
                raise MusicConflictError("Idempotency-Key already used with different music generation parameters")
            db.rollback()
            return existing

    plan_name = plan_for(tenant).name
    limits = plan_limit_for(plan_name)
    max_dur = min(model.max_duration_s, limits.max_duration_s)
    if duration_s < model.min_duration_s or duration_s > max_dur:
        db.rollback()
        raise MusicValidationError(
            f"duration_s must be between {model.min_duration_s} and {max_dur} seconds for plan '{plan_name}' "
            f"and model '{model.id}'"
        )

    used, monthly_limit, retry_after = tenant_monthly_tracks_used(db, tenant, cur)
    if used >= monthly_limit:
        db.rollback()
        audit("music_quota_exhausted", model_id=model.id, plan=plan_name, used=used, limit=monthly_limit)
        raise MusicQuotaExceededError(
            f"this plan's monthly budget of {monthly_limit} AI music tracks is used up",
            retry_after_s=retry_after,
        )

    stored_count = int(
        db.scalar(select(func.count()).select_from(MusicTrack).where(MusicTrack.tenant_id == tenant_id)) or 0
    )
    if stored_count >= limits.max_stored_tracks:
        db.rollback()
        raise MusicQuotaExceededError(
            f"plan '{plan_name}' allows at most {limits.max_stored_tracks} stored AI music tracks; delete unused tracks"
        )

    # Paid provider pre-flight: approval, credentials, configured unit price, unified spend cap, per-track cap.
    estimated_usd = 0.0
    if model.paid:
        if not approve_paid:
            db.rollback()
            raise MusicValidationError(
                f"paid commercial model {model.id!r} requires explicit approval (approve_paid=true)"
            )
        has_injected = (
            (model.provider == "fal" and fal_client is not None)
            or (model.provider == "replicate" and replicate_client is not None)
            or (model.provider == "elevenlabs" and http_client is not None)
        )
        configured, config_reason = is_model_configured(settings, model)
        if not configured and not has_injected:
            db.rollback()
            raise MusicProviderUnavailableError(config_reason or f"provider {model.provider!r} is not configured")

        est, _, price_reason = estimate_music_cost(settings, model, duration_s)
        if est is None:
            db.rollback()
            raise MusicValidationError(price_reason or f"unit price not configured for {model.id}")
        estimated_usd = est
        if estimated_usd > settings.music_max_usd_per_track + 1e-12:
            db.rollback()
            raise MusicQuotaExceededError(
                f"estimated cost ${estimated_usd:.6f} USD exceeds per-track cap "
                f"${settings.music_max_usd_per_track:.6f} USD (VS_MUSIC_MAX_USD_PER_TRACK)"
            )
        try:
            check_unified_cap_in_session(
                db,
                settings,
                tenant_id,
                requested_micros=to_micros_ceil(estimated_usd),
                operation=f"music.{model.id}",
                now=cur,
                lock=False,
            )
        except TenantSpendCapExceeded as exc:
            db.rollback()
            raise MusicQuotaExceededError(str(exc), retry_after_s=exc.retry_after_s) from exc

    # Release tenant lock before executing external I/O or synthesis.
    db.rollback()

    track_id = uuid.uuid4()
    reservation_id: uuid.UUID | None = None
    actual_cost_usd = 0.0
    budget: CostBudget | None = None
    reservation: Any = None
    provider_request_id: str | None = None

    if model.paid:
        budget = CostBudget.for_job(
            settings,
            settings.music_max_usd_per_track,
            tenant_id=tenant_id,
            job_id=None,
            provider=model.provider,
            model=model.upstream_model,
            price_version="configured-music-v1",
            session_factory=session_factory,
        )
        res_key = idem_key or f"music:{track_id}"
        try:
            reservation = budget.reserve(
                estimated_usd,
                f"music:{model.id}",
                idempotency_key=res_key,
                provider=model.provider,
                model=model.upstream_model,
                input_hash=fingerprint,
            )
        except BudgetCapExceeded as exc:
            raise MusicQuotaExceededError(str(exc), retry_after_s=60) from exc
        except ProviderError as exc:
            raise MusicConflictError(str(exc)) from exc
        reservation_id = getattr(reservation, "entry_id", None)

    resolved_seed = deterministic_seed(cleaned_prompt, mood, genre, resolved_bpm, duration_s, seed)

    with tempfile.TemporaryDirectory(prefix="vs-music-gen-") as scratch:
        out_wav = Path(scratch) / "track.wav"
        try:
            if model.provider == "procedural":
                resolved_bpm, resolved_seed = synthesize_procedural_music(
                    out_wav,
                    prompt=cleaned_prompt,
                    duration_s=duration_s,
                    mood=mood,
                    genre=genre,
                    bpm=resolved_bpm,
                    seed=resolved_seed,
                )
            elif model.provider == "fal":
                provider_request_id = _run_fal_music(
                    model,
                    prompt=cleaned_prompt,
                    duration_s=duration_s,
                    seed=resolved_seed,
                    out_wav=out_wav,
                    settings=settings,
                    fal_client=fal_client,
                    on_submitted=(
                        lambda rid: (
                            budget.record_request(reservation, provider_request_id=rid)
                            if budget and reservation and rid
                            else None
                        )
                    ),
                )
            elif model.provider == "replicate":
                provider_request_id = _run_replicate_music(
                    model,
                    prompt=cleaned_prompt,
                    duration_s=duration_s,
                    seed=resolved_seed,
                    out_wav=out_wav,
                    settings=settings,
                    replicate_client=replicate_client,
                    on_submitted=(
                        lambda rid: (
                            budget.record_request(reservation, provider_request_id=rid)
                            if budget and reservation and rid
                            else None
                        )
                    ),
                )
            elif model.provider == "elevenlabs":
                provider_request_id = _run_elevenlabs_music(
                    model,
                    prompt=cleaned_prompt,
                    duration_s=duration_s,
                    out_wav=out_wav,
                    settings=settings,
                    http_client=http_client,
                    on_submitted=(
                        lambda rid: (
                            budget.record_request(reservation, provider_request_id=rid)
                            if budget and reservation and rid
                            else None
                        )
                    ),
                )
            else:
                raise MusicProviderUnavailableError(f"unsupported provider {model.provider!r}")

            probed = probe_audio(out_wav)
            if budget is not None and reservation is not None:
                budget.settle(reservation, estimated_usd, provider_request_id=provider_request_id)
                actual_cost_usd = estimated_usd
        except ProviderError as exc:
            if budget is not None and reservation is not None:
                if not exc.retryable and provider_request_id is None:
                    budget.release(reservation, note=str(exc)[:100])
                else:
                    budget.mark_uncertain(reservation, note=str(exc)[:100])
            raise MusicProviderUnavailableError(str(exc)) from exc
        except MusicGenError:
            if budget is not None and reservation is not None:
                budget.mark_uncertain(reservation, note="music generation failed after submission")
            raise
        except Exception as exc:
            if budget is not None and reservation is not None:
                budget.mark_uncertain(reservation, note=str(exc)[:100])
            raise MusicProviderUnavailableError(f"music generation failed: {exc}") from exc

        object_key, size_bytes, sha256_hex = persist_track_bytes(settings, tenant_id, track_id, out_wav)

    provenance = {
        "source": f"ai-music:{model.provider}",
        "model_id": model.id,
        "upstream_model": model.upstream_model,
        "commercial_use_permitted": True,
        "license_id": model.license_id,
        "license_summary": model.license_summary,
        "license_doc": model.license_doc,
        "copyright_policy": COPYRIGHT_POLICY,
        "instrumental": True,
        "seed": resolved_seed,
        "bpm": resolved_bpm,
        "mood": mood,
        "genre": genre,
        "sha256": sha256_hex,
        "provider_request_id": provider_request_id,
    }

    row = MusicTrack(
        id=track_id,
        tenant_id=tenant_id,
        title=clean_title,
        prompt=cleaned_prompt,
        model_id=model.id,
        provider=model.provider,
        upstream_model=model.upstream_model,
        mood=mood,
        genre=genre,
        bpm=resolved_bpm,
        seed=resolved_seed,
        instrumental=True,
        duration_ms=probed["duration_ms"],
        sample_rate=probed["sample_rate"],
        channels=probed["channels"],
        audio_codec=probed["audio_codec"],
        content_type="audio/wav",
        size_bytes=size_bytes,
        sha256=sha256_hex,
        object_key=object_key,
        commercial_use_permitted=True,
        license_id=model.license_id,
        license_summary=model.license_summary,
        provenance=provenance,
        cost_usd=actual_cost_usd,
        reservation_id=reservation_id,
        media_id=None,
        idempotency_key=idem_key,
        request_sha256=fingerprint,
        created_at=cur,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    if save_to_library:
        row, _ = save_track_to_media_library(db, settings, tenant_id, row)

    audit(
        "music_track_generated",
        track_id=str(row.id),
        model_id=row.model_id,
        provider=row.provider,
        duration_ms=row.duration_ms,
        cost_usd=row.cost_usd,
        commercial_use_permitted=row.commercial_use_permitted,
    )
    return row


def list_music_tracks(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    model_id: str | None = None,
    mood: str | None = None,
    genre: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[MusicTrack]:
    stmt = select(MusicTrack).where(MusicTrack.tenant_id == tenant_id)
    if model_id:
        stmt = stmt.where(MusicTrack.model_id == model_id)
    if mood:
        stmt = stmt.where(MusicTrack.mood == mood)
    if genre:
        stmt = stmt.where(MusicTrack.genre == genre)
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(MusicTrack.title).like(needle) | func.lower(MusicTrack.prompt).like(needle))
    stmt = stmt.order_by(MusicTrack.created_at.desc()).limit(max(1, min(limit, 200))).offset(max(0, offset))
    return list(db.execute(stmt).scalars().all())


def get_music_track(db: Session, tenant_id: uuid.UUID, track_id: uuid.UUID) -> MusicTrack:
    row = db.execute(
        select(MusicTrack).where(MusicTrack.id == track_id, MusicTrack.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise MusicNotFoundError("music track not found")
    return row


def delete_music_track(db: Session, settings: Settings, tenant_id: uuid.UUID, track_id: uuid.UUID) -> dict[str, Any]:
    row = get_music_track(db, tenant_id, track_id)
    delete_track_storage(settings, row)
    db.delete(row)
    db.commit()
    audit("music_track_deleted", track_id=str(track_id))
    return {"deleted": True, "track_id": str(track_id)}


def serialize_track(row: MusicTrack) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "title": row.title,
        "prompt": row.prompt,
        "model_id": row.model_id,
        "provider": row.provider,
        "upstream_model": row.upstream_model,
        "mood": row.mood,
        "genre": row.genre,
        "bpm": row.bpm,
        "seed": row.seed,
        "instrumental": row.instrumental,
        "duration_ms": row.duration_ms,
        "sample_rate": row.sample_rate,
        "channels": row.channels,
        "audio_codec": row.audio_codec,
        "content_type": row.content_type,
        "size_bytes": row.size_bytes,
        "sha256": row.sha256,
        "object_key": row.object_key,
        "commercial_use_permitted": row.commercial_use_permitted,
        "license_id": row.license_id,
        "license_summary": row.license_summary,
        "provenance": dict(row.provenance or {}),
        "cost_usd": float(row.cost_usd or 0.0),
        "reservation_id": str(row.reservation_id) if row.reservation_id else None,
        "media_id": str(row.media_id) if row.media_id else None,
        "created_at": row.created_at.isoformat(),
    }


def make_wav_bytes(duration_s: float = 1.0, freq_hz: float = 440.0, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Small deterministic stereo WAV generator helper for tests and mock HTTP responses."""
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)
    sig = (np.sin(2.0 * math.pi * freq_hz * t) * 0.45 * 32767.0).astype("<i2")
    interleaved = np.empty(n * 2, dtype="<i2")
    interleaved[0::2] = sig
    interleaved[1::2] = sig
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(interleaved.tobytes())
    return buf.getvalue()
