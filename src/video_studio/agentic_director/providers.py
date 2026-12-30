"""Swappable premium generators, commercial-license checks, voice policy, and budget-ledger integration.

Every paid provider call goes through `providers.budget.CostBudget` (reserve -> record_request -> settle /
release / mark_uncertain) with a recorded `provider_request_id` and verified commercial license entry.

Providers:
  - Higgsfield (`HIGGSFIELD_API_KEY_ID` / `HIGGSFIELD_API_KEY_SECRET`): Nano Banana images, Seedance i2v
  - fal.ai (`FAL_KEY` / `VS_FAL_API_KEY`): Nano Banana Pro, Seedance/Kling i2v, paid Gemini 2.5 Pro TTS,
    Whisper word alignment, ElevenLabs instrumental music beds (preferred default over free-tier quotas)
  - Gemini (`GEMINI_API_KEY` / `VS_GEMINI_API_KEY`): Gemini image models
  - Colab GPU (owner-only, hard-gated behind `VS_COLAB_ENABLED` + `VS_COLAB_OWNER_TENANT_IDS`, commercial
    open models only, always disconnects in `finally`)
"""

from __future__ import annotations

import base64
import hashlib
import os
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from PIL import Image, ImageDraw

from video_studio.agentic_director.models import CostLogEntry, StyleFrame
from video_studio.config import Settings
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget

ProviderName = Literal["higgsfield", "fal", "gemini", "colab", "offline"]


@dataclass(frozen=True, slots=True)
class ModelLicenseRecord:
    provider: str
    model: str
    license_name: str
    commercial_allowed: bool
    unit: str
    estimated_usd: float
    notes: str = ""


# Commercial-license registry checked before every generation call.
# Non-commercial weights (e.g., FLUX.1-dev) are explicitly marked commercial_allowed=False and blocked.
COMMERCIAL_LICENSES: dict[str, ModelLicenseRecord] = {
    "higgsfield:nano-banana-pro": ModelLicenseRecord(
        provider="higgsfield",
        model="nano-banana-pro",
        license_name="Higgsfield Commercial API ToS",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.12,
        notes="High-consistency still image generation",
    ),
    "higgsfield:seedance-v1-pro": ModelLicenseRecord(
        provider="higgsfield",
        model="seedance-v1-pro",
        license_name="Higgsfield Commercial API ToS (Seedance)",
        commercial_allowed=True,
        unit="clip",
        estimated_usd=0.35,
        notes="Image-to-video animation anchored on style frame",
    ),
    "fal:fal-ai/nano-banana-pro": ModelLicenseRecord(
        provider="fal",
        model="fal-ai/nano-banana-pro",
        license_name="fal.ai Commercial API ToS (Nano Banana Pro)",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.15,
        notes="2K illustration/engraving generation",
    ),
    "fal:fal-ai/seedance-v1-pro": ModelLicenseRecord(
        provider="fal",
        model="fal-ai/seedance-v1-pro",
        license_name="fal.ai Commercial API ToS (Seedance)",
        commercial_allowed=True,
        unit="clip",
        estimated_usd=0.30,
        notes="Image-to-video generation",
    ),
    "fal:fal-ai/gemini-tts": ModelLicenseRecord(
        provider="fal",
        model="fal-ai/gemini-tts",
        license_name="fal.ai Commercial API ToS (Gemini 2.5 Pro TTS)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.08,
        notes="Paid endpoint avoiding free-tier 10/day quota; supports separate style_instructions field",
    ),
    "fal:fal-ai/whisper": ModelLicenseRecord(
        provider="fal",
        model="fal-ai/whisper",
        license_name="MIT (Whisper) via fal.ai Commercial API",
        commercial_allowed=True,
        unit="call",
        estimated_usd=0.002,
        notes="Word-level timestamp transcription",
    ),
    "fal:fal-ai/elevenlabs/music": ModelLicenseRecord(
        provider="fal",
        model="fal-ai/elevenlabs/music",
        license_name="ElevenLabs Commercial Music via fal.ai",
        commercial_allowed=True,
        unit="minute",
        estimated_usd=0.80,
        notes="Instrumental act-based music beds",
    ),
    "fish_audio:s1": ModelLicenseRecord(
        provider="fish_audio",
        model="s1",
        license_name="Fish Audio Commercial API ToS (stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.015,
        notes="Stock synthetic TTS via Fish Audio Speak v1",
    ),
    "fish_audio:s2-pro": ModelLicenseRecord(
        provider="fish_audio",
        model="s2-pro",
        license_name="Fish Audio Commercial API ToS (stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.015,
        notes="Stock synthetic TTS via Fish Audio Speak v1",
    ),
    "fish_audio:s2.1-pro": ModelLicenseRecord(
        provider="fish_audio",
        model="s2.1-pro",
        license_name="Fish Audio Commercial API ToS (stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.015,
        notes="Stock synthetic TTS via Fish Audio Speak v1",
    ),
    "fish_audio:s2.1-pro-free": ModelLicenseRecord(
        provider="fish_audio",
        model="s2.1-pro-free",
        license_name="Fish Audio Developer API ToS (stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.0,
        notes="Developer tier stock synthetic TTS via Fish Audio Speak v1",
    ),
    "fish_audio:drama-3": ModelLicenseRecord(
        provider="fish_audio",
        model="drama-3",
        license_name="Fish Audio Commercial API ToS (stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.015,
        notes="Stock synthetic TTS via Fish Audio Speak v1",
    ),
    "deepgram:aura-2-thalia-en": ModelLicenseRecord(
        provider="deepgram",
        model="aura-2-thalia-en",
        license_name="Deepgram Commercial API ToS (Aura-2 stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.03,
        notes="Stock synthetic Aura-2 voice via Deepgram /v1/speak",
    ),
    "deepgram:aura-2-orion-en": ModelLicenseRecord(
        provider="deepgram",
        model="aura-2-orion-en",
        license_name="Deepgram Commercial API ToS (Aura-2 stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.03,
        notes="Stock synthetic Aura-2 voice via Deepgram /v1/speak",
    ),
    "deepgram:aura-2-apollo-en": ModelLicenseRecord(
        provider="deepgram",
        model="aura-2-apollo-en",
        license_name="Deepgram Commercial API ToS (Aura-2 stock synthetic voice)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.03,
        notes="Stock synthetic Aura-2 voice via Deepgram /v1/speak",
    ),
    "gemini:gemini-2.5-pro-tts": ModelLicenseRecord(
        provider="gemini",
        model="gemini-2.5-pro-tts",
        license_name="Google Gemini API Paid Commercial Terms (TTS)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.08,
        notes="Paid Gemini TTS with separate systemInstruction (never spoken)",
    ),
    "gemini:gemini-2.5-flash-preview-tts": ModelLicenseRecord(
        provider="gemini",
        model="gemini-2.5-flash-preview-tts",
        license_name="Google Gemini API Paid Commercial Terms (Flash TTS)",
        commercial_allowed=True,
        unit="1k_chars",
        estimated_usd=0.04,
        notes="Paid Gemini Flash TTS with separate systemInstruction (never spoken)",
    ),
    "cc0:bundled-ambient-pulse": ModelLicenseRecord(
        provider="cc0",
        model="bundled-ambient-pulse",
        license_name="CC0-1.0 (original work, Video Studio)",
        commercial_allowed=True,
        unit="track",
        estimated_usd=0.0,
        notes="Bundled CC0 1.0 fallback instrumental music bed",
    ),
    "cc0:procedural-act-bed": ModelLicenseRecord(
        provider="cc0",
        model="procedural-act-bed",
        license_name="CC0-1.0 (original procedural synthesis, Video Studio)",
        commercial_allowed=True,
        unit="track",
        estimated_usd=0.0,
        notes="Procedural fallback instrumental music bed",
    ),
    "gemini:gemini-2.5-flash-image": ModelLicenseRecord(
        provider="gemini",
        model="gemini-2.5-flash-image",
        license_name="Google Gemini API Paid Commercial Terms",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.04,
        notes="Paid Gemini image generation",
    ),
    "gemini:imagen-3.0-generate-002": ModelLicenseRecord(
        provider="gemini",
        model="imagen-3.0-generate-002",
        license_name="Google Vertex/Gemini Commercial Terms (Imagen 3)",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.04,
        notes="Paid Imagen 3 generation",
    ),
    "colab:flux.1-schnell": ModelLicenseRecord(
        provider="colab",
        model="flux.1-schnell",
        license_name="Apache-2.0 (Owner-only Colab R&D)",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.01,
        notes="Owner-only GPU compute; never multi-tenant serving",
    ),
    "colab:wan-2.1": ModelLicenseRecord(
        provider="colab",
        model="wan-2.1",
        license_name="Apache-2.0 (Owner-only Colab R&D)",
        commercial_allowed=True,
        unit="clip",
        estimated_usd=0.03,
        notes="Owner-only GPU compute; never multi-tenant serving",
    ),
    "colab:flux.1-dev": ModelLicenseRecord(
        provider="colab",
        model="flux.1-dev",
        license_name="FLUX.1-dev Non-Commercial License",
        commercial_allowed=False,
        unit="image",
        estimated_usd=0.0,
        notes="Blocked: non-commercial weights",
    ),
    "offline:deterministic-still": ModelLicenseRecord(
        provider="offline",
        model="deterministic-still",
        license_name="Original procedural render (MIT/internal)",
        commercial_allowed=True,
        unit="image",
        estimated_usd=0.0,
        notes="Offline deterministic fixture still",
    ),
    "offline:deterministic-i2v": ModelLicenseRecord(
        provider="offline",
        model="deterministic-i2v",
        license_name="Original procedural render (MIT/internal)",
        commercial_allowed=True,
        unit="clip",
        estimated_usd=0.0,
        notes="Offline deterministic fixture clip",
    ),
}


class CommercialLicenseError(ProviderError):
    """Raised when a requested model lacks commercial clearance."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class VoicePolicyError(ProviderError):
    """Raised when a voice violates the stock-synthetic or single-model consistency policy."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ColabAccessError(ProviderError):
    """Raised when a non-owner or disabled environment attempts to use the Colab GPU backend."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def check_commercial_license(provider: str, model: str) -> ModelLicenseRecord:
    """Verify that `(provider, model)` is explicitly cleared for commercial use."""
    key = f"{provider}:{model}"
    rec = COMMERCIAL_LICENSES.get(key)
    if rec is None:
        raise CommercialLicenseError(f"Unverified model license for {key!r}; add a commercial audit record first.")
    if not rec.commercial_allowed:
        raise CommercialLicenseError(
            f"Model {key!r} is NOT commercially licensed ({rec.license_name}); blocked by license policy."
        )
    return rec


# Stock synthetic voices allowed by Fable 5.2 learning (e): no marketplace clones of real people.
STOCK_SYNTHETIC_VOICES: frozenset[str] = frozenset(
    {
        "Charon",
        "Orus",
        "Algieba",
        "Sadaltager",
        "Kore",
        "Puck",
        "Fenrir",
        "Zephyr",
        "aura-2-thalia-en",
        "aura-2-orion-en",
        "aura-2-apollo-en",
        "af_heart",
        "bf_emma",
        "am_adam",
        "espeak-en",
        "offline-charon",
        "fish-default",
    }
)

_FORBIDDEN_VOICE_PREFIXES: tuple[str, ...] = (
    "fish-marketplace:",
    "fish_marketplace:",
    "marketplace:",
    "clone:",
    "celebrity:",
    "voicebox:",
    "real-person:",
)

_FREE_TIER_QUOTA_MODELS: frozenset[str] = frozenset(
    {
        "gemini-3.8-flash-tts-free",
        "gemini-2.5-flash-tts-free",
        "gemini-free-tts",
    }
)


class VoicePolicyValidator:
    """Enforces Fable 5.2 learnings (e) and (j):
    - Stock synthetic voices only (blocks marketplace clones of real people).
    - Single consistent TTS model + voice across the entire video (never mix voices after a quota hit).
    - Avoids free-tier Gemini TTS (10/day cap) by defaulting to paid fal endpoints within budget.
    """

    def __init__(self, voice_model: str, voice_id: str, *, approved_fish_voices: Collection[str] = ()) -> None:
        self._approved_fish_voices = approved_fish_voices
        self.validate_voice(voice_id, voice_model, self._approved_fish_voices)
        self.voice_model = self.normalize_voice_model(voice_model)
        self.voice_id = voice_id
        self._locked_model: str | None = None
        self._locked_voice: str | None = None
        self._scene_models: dict[str, tuple[str, str]] = {}

    @staticmethod
    def validate_voice(voice_id: str, voice_model: str = "", approved_fish_voices: Collection[str] = ()) -> None:
        raw = (voice_id or "").strip()
        lower = raw.lower()
        if not raw:
            raise VoicePolicyError("voice_id is required")
        if any(lower.startswith(prefix) for prefix in _FORBIDDEN_VOICE_PREFIXES):
            raise VoicePolicyError(
                f"Voice {voice_id!r} rejected: marketplace or real-person voice clones are forbidden; "
                "use a stock synthetic voice."
            )
        fish = (voice_model or "").strip().lower().partition(":")[0] in ("fish", "fish_audio")
        if raw not in STOCK_SYNTHETIC_VOICES and not (fish and raw.removeprefix("fish:") in approved_fish_voices):
            raise VoicePolicyError(
                f"Voice {voice_id!r} is not in the audited stock synthetic voice list; "
                "refusing potential real-person clone."
            )

    @staticmethod
    def normalize_voice_model(voice_model: str) -> str:
        raw = (voice_model or "").strip()
        if not raw or raw.lower() in _FREE_TIER_QUOTA_MODELS:
            # Ops lesson (j): Gemini free-tier TTS caps at 10 req/day -> default to paid fal endpoint.
            return "fal-ai/gemini-tts:gemini-2.5-pro-tts"
        return raw

    def record_scene_voice(self, scene_id: str, voice_model: str, voice_id: str) -> None:
        self.validate_voice(voice_id, voice_model, self._approved_fish_voices)
        if self._locked_model is None:
            self._locked_model = voice_model
            self._locked_voice = voice_id
        elif voice_model != self._locked_model or voice_id != self._locked_voice:
            raise VoicePolicyError(
                f"Voice model/id mismatch on scene {scene_id!r}: got ({voice_model!r}, {voice_id!r}) "
                f"but video is locked to ({self._locked_model!r}, {self._locked_voice!r}). "
                "Re-record all scenes on one consistent model instead of mixing voices."
            )
        self._scene_models[scene_id] = (voice_model, voice_id)

    def reset_for_full_rerecord(self, new_voice_model: str, new_voice_id: str) -> None:
        """Switch the entire video to a new consistent paid voice model (discarding prior partial scenes)."""
        self.validate_voice(new_voice_id, new_voice_model, self._approved_fish_voices)
        self.voice_model = self.normalize_voice_model(new_voice_model)
        self.voice_id = new_voice_id
        self._locked_model = None
        self._locked_voice = None
        self._scene_models.clear()

    @property
    def is_consistent(self) -> bool:
        if not self._scene_models:
            return True
        return len(set(self._scene_models.values())) == 1


@dataclass(frozen=True)
class GeneratedAsset:
    path: Path
    kind: Literal["image", "video"]
    provider: str
    model: str
    provider_request_id: str
    commercial_license: str
    commercial_allowed: bool
    cost_usd: float
    style_frame_name: str
    ai_generated: bool = True


class PremiumGenerator(Protocol):
    name: str

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset: ...

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset: ...


def _anchored_prompt(prompt: str, style_frame: StyleFrame) -> str:
    return f"{prompt.strip()}. {style_frame.prompt_anchor()}"


def _reserve_and_settle(
    budget: CostBudget | None,
    *,
    provider: str,
    model: str,
    operation: str,
    estimated_usd: float,
    idempotency_key: str,
    license_rec: ModelLicenseRecord,
    cost_log: list[CostLogEntry],
    execute: Callable[[], tuple[str, float, Path]],
) -> tuple[str, float, Path]:
    """Run one paid provider call inside CostBudget reserve -> record_request -> settle/release."""
    reservation = None
    license_meta = {
        "commercial_license": license_rec.license_name,
        "commercial_allowed": license_rec.commercial_allowed,
    }
    if budget is not None:
        reservation = budget.reserve(
            estimated_usd,
            operation,
            provider=provider,
            model=model,
            idempotency_key=idempotency_key,
        )
    try:
        request_id, actual_usd, out_path = execute()
    except ProviderError as exc:
        if reservation is not None and budget is not None:
            target = reservation if hasattr(reservation, "idempotency_key") else str(reservation.request_id)
            if exc.retryable:
                budget.mark_uncertain(target, reason=str(exc))
            else:
                budget.release(target, reason=str(exc))
        raise
    except Exception as exc:
        if reservation is not None and budget is not None:
            target = reservation if hasattr(reservation, "idempotency_key") else str(reservation.request_id)
            budget.release(target, reason=str(exc))
        raise

    if reservation is not None and budget is not None:
        if hasattr(reservation, "idempotency_key"):
            budget.record_request(reservation, provider_request_id=request_id, provider_meta=license_meta)
            budget.settle(reservation, actual_usd, provider_request_id=request_id, provider_meta=license_meta)
        else:
            budget.settle(str(reservation.request_id), actual_usd, provider_request_id=request_id)

    cost_log.append(
        CostLogEntry(
            provider=provider,
            model=model,
            operation=operation,
            estimated_usd=estimated_usd,
            settled_usd=actual_usd,
            provider_request_id=request_id,
            commercial_license=license_rec.license_name,
            commercial_allowed=license_rec.commercial_allowed,
            status="settled",
        )
    )
    return request_id, actual_usd, out_path


class HiggsfieldProvider:
    """Higgsfield API provider: Nano Banana Pro images & Seedance image-to-video."""

    name = "higgsfield"
    BASE_URL = "https://platform.higgsfield.ai/v1"

    def __init__(
        self,
        api_key_id: str,
        api_key_secret: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key_id = api_key_id
        self.api_key_secret = api_key_secret
        self._http = http_client

    def _headers(self, idempotency_key: str) -> dict[str, str]:
        return {
            "hf-api-key": self.api_key_id,
            "hf-secret": self.api_key_secret,
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/json",
        }

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "nano-banana-pro"
        lic = check_commercial_license(self.name, model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=120.0)
            close_after = self._http is None
            try:
                resp = client.post(
                    f"{self.BASE_URL}/images/generations",
                    headers=self._headers(idempotency_key),
                    json={
                        "model": model,
                        "prompt": full_prompt,
                        "width": width,
                        "height": height,
                        "seed": style_frame.seed,
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"Higgsfield image HTTP {resp.status_code}",
                        retryable=resp.status_code in (429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(data.get("request_id") or data.get("id") or f"hf_{uuid.uuid4().hex[:12]}")
                actual_usd = float(data.get("cost_usd", lic.estimated_usd))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if "image_base64" in data:
                    out_path.write_bytes(base64.b64decode(data["image_base64"]))
                elif "image_url" in data:
                    url = str(data["image_url"])
                    netguard.require_public_https(url)
                    dl = client.get(url)
                    dl.raise_for_status()
                    out_path.write_bytes(dl.content)
                else:
                    raise ProviderError("Higgsfield response missing image payload", retryable=False)
                return req_id, actual_usd, out_path
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_image",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="image",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "seedance-v1-pro"
        lic = check_commercial_license(self.name, model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=180.0)
            close_after = self._http is None
            try:
                payload: dict[str, Any] = {
                    "model": model,
                    "prompt": full_prompt,
                    "width": width,
                    "height": height,
                    "duration_s": duration_s,
                    "seed": style_frame.seed,
                }
                if image_path is not None and image_path.is_file():
                    payload["image_base64"] = base64.b64encode(image_path.read_bytes()).decode("ascii")
                resp = client.post(
                    f"{self.BASE_URL}/videos/image-to-video",
                    headers=self._headers(idempotency_key),
                    json=payload,
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"Higgsfield Seedance HTTP {resp.status_code}",
                        retryable=resp.status_code in (429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(data.get("request_id") or data.get("id") or f"hfv_{uuid.uuid4().hex[:12]}")
                actual_usd = float(data.get("cost_usd", lic.estimated_usd))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if "video_base64" in data:
                    out_path.write_bytes(base64.b64decode(data["video_base64"]))
                elif "video_url" in data:
                    url = str(data["video_url"])
                    netguard.require_public_https(url)
                    dl = client.get(url)
                    dl.raise_for_status()
                    out_path.write_bytes(dl.content)
                else:
                    raise ProviderError("Higgsfield Seedance response missing video payload", retryable=False)
                return req_id, actual_usd, out_path
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_i2v",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="video",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )


class FalPremiumProvider:
    """fal.ai paid provider (Nano Banana Pro images, Seedance i2v, Gemini TTS, Whisper, ElevenLabs Music)."""

    name = "fal"
    BASE_URL = "https://fal.run"

    def __init__(self, api_key: str, *, http_client: httpx.Client | None = None) -> None:
        self.api_key = api_key
        self._http = http_client

    def _headers(self, idempotency_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Key {self.api_key}",
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/json",
        }

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "fal-ai/nano-banana-pro"
        lic = check_commercial_license(self.name, model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=120.0)
            close_after = self._http is None
            try:
                resp = client.post(
                    f"{self.BASE_URL}/{model}",
                    headers=self._headers(idempotency_key),
                    json={
                        "prompt": full_prompt,
                        "image_size": {"width": width, "height": height},
                        "seed": style_frame.seed,
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"fal image HTTP {resp.status_code}",
                        retryable=resp.status_code in (429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(
                    resp.headers.get("x-fal-request-id") or data.get("request_id") or f"fal_{uuid.uuid4().hex[:12]}"
                )
                actual_usd = float(data.get("cost_usd", lic.estimated_usd))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                images = data.get("images") or []
                if images and isinstance(images[0], dict) and images[0].get("url"):
                    url = str(images[0]["url"])
                    netguard.require_public_https(url)
                    dl = client.get(url)
                    dl.raise_for_status()
                    out_path.write_bytes(dl.content)
                elif "image_base64" in data:
                    out_path.write_bytes(base64.b64decode(data["image_base64"]))
                else:
                    raise ProviderError("fal image response missing images[0].url", retryable=False)
                return req_id, actual_usd, out_path
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_image",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="image",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "fal-ai/seedance-v1-pro"
        lic = check_commercial_license(self.name, model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=180.0)
            close_after = self._http is None
            try:
                payload: dict[str, Any] = {
                    "prompt": full_prompt,
                    "aspect_ratio": "16:9" if width >= height else "9:16",
                    "duration": str(int(max(3, round(duration_s)))),
                    "seed": style_frame.seed,
                }
                if image_path is not None and image_path.is_file():
                    payload["image_data_uri"] = "data:image/png;base64," + base64.b64encode(
                        image_path.read_bytes()
                    ).decode("ascii")
                resp = client.post(
                    f"{self.BASE_URL}/{model}",
                    headers=self._headers(idempotency_key),
                    json=payload,
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"fal video HTTP {resp.status_code}",
                        retryable=resp.status_code in (429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(
                    resp.headers.get("x-fal-request-id") or data.get("request_id") or f"falv_{uuid.uuid4().hex[:12]}"
                )
                actual_usd = float(data.get("cost_usd", lic.estimated_usd))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                video_obj = data.get("video") or {}
                if isinstance(video_obj, dict) and video_obj.get("url"):
                    url = str(video_obj["url"])
                    netguard.require_public_https(url)
                    dl = client.get(url)
                    dl.raise_for_status()
                    out_path.write_bytes(dl.content)
                elif "video_base64" in data:
                    out_path.write_bytes(base64.b64decode(data["video_base64"]))
                else:
                    raise ProviderError("fal video response missing video.url", retryable=False)
                return req_id, actual_usd, out_path
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_i2v",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="video",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )


class GeminiImageProvider:
    """Google Gemini paid image generation provider (`GEMINI_API_KEY` / `VS_GEMINI_API_KEY`)."""

    name = "gemini"
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-2.5-flash-image",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self._http = http_client

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        lic = check_commercial_license(self.name, self.model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=120.0)
            close_after = self._http is None
            try:
                resp = client.post(
                    f"{self.BASE_URL}/models/{self.model}:generateContent",
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": full_prompt}]}],
                        "generationConfig": {"responseModalities": ["IMAGE"]},
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"Gemini image HTTP {resp.status_code}",
                        retryable=resp.status_code in (429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(data.get("responseId") or f"gem_{uuid.uuid4().hex[:12]}")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                b64_data = None
                for cand in data.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        inline = part.get("inlineData") or {}
                        if inline.get("data"):
                            b64_data = inline["data"]
                            break
                if not b64_data:
                    raise ProviderError("Gemini image response missing inlineData", retryable=False)
                out_path.write_bytes(base64.b64decode(b64_data))
                return req_id, lic.estimated_usd, out_path
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model,
            operation="director_image",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="image",
            provider=self.name,
            model=self.model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        raise ProviderError(
            "GeminiImageProvider supports still images only; route video to Higgsfield/fal", retryable=False
        )


class ColabGpuProvider:
    """Owner-only Colab GPU backend (hard-gated behind `VS_COLAB_ENABLED` and `VS_COLAB_OWNER_TENANT_IDS`)."""

    name = "colab"

    def __init__(
        self,
        settings: Settings,
        *,
        tenant_id: str | None,
        http_client: httpx.Client | None = None,
        model: str = "flux.1-schnell",
    ) -> None:
        self.settings = settings
        self.tenant_id = tenant_id
        self.model = model
        self._http = http_client
        self.disconnected = False

    def _assert_owner_access(self) -> None:
        if not self.settings.colab_enabled:
            raise ColabAccessError("Owner-only Colab GPU backend is disabled (VS_COLAB_ENABLED=false).")
        allowed = {str(tid) for tid in self.settings.colab_owner_tenant_ids}
        if not self.tenant_id or (allowed and str(self.tenant_id) not in allowed):
            raise ColabAccessError(
                "Colab GPU compute is strictly restricted to owner/internal tenants "
                "and cannot serve multi-tenant customers."
            )

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        self._assert_owner_access()
        lic = check_commercial_license(self.name, self.model)
        full_prompt = _anchored_prompt(prompt, style_frame)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=180.0)
            close_after = self._http is None
            endpoint = self.settings.colab_endpoint_url.rstrip("/")
            if not endpoint:
                raise ColabAccessError("VS_COLAB_ENDPOINT_URL is not configured.")
            try:
                resp = client.post(
                    f"{endpoint}/v1/comfyui/generate",
                    json={
                        "model": self.model,
                        "prompt": full_prompt,
                        "width": width,
                        "height": height,
                        "seed": style_frame.seed,
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(f"Colab GPU HTTP {resp.status_code}", retryable=resp.status_code >= 500)
                data = resp.json()
                req_id = str(data.get("request_id") or f"colab_{uuid.uuid4().hex[:12]}")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(base64.b64decode(data["image_base64"]))
                return req_id, lic.estimated_usd, out_path
            finally:
                # Session hygiene: always disconnect runtime so idle GPUs never burn units.
                self.disconnected = True
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model,
            operation="director_colab_image",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="image",
            provider=self.name,
            model=self.model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        self._assert_owner_access()
        lic = check_commercial_license(self.name, "wan-2.1")
        raise ProviderError(
            f"Colab video generation ({lic.model}) requires a live Colab runtime endpoint",
            retryable=False,
        )


class OfflineFixtureMediaProvider:
    """Deterministic local media provider for offline runs and tests (still exercises budget & license checks)."""

    name = "offline"

    def __init__(self, *, simulated_cost_usd: float = 0.05) -> None:
        self.simulated_cost_usd = simulated_cost_usd

    def generate_image(
        self,
        prompt: str,
        *,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "deterministic-still"
        lic = check_commercial_license(self.name, model)

        def _call() -> tuple[str, float, Path]:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            bg = style_frame.palette.get("bg", "#101828")
            accent = style_frame.palette.get("accent", "#F59E0B")
            ink = style_frame.palette.get("ink", "#F8FAFC")
            img = Image.new("RGB", (width, height), bg)
            draw = ImageDraw.Draw(img)
            # Subtle deterministic engraving-like horizontal lines + framing
            digest = hashlib.sha256(f"{prompt}:{style_frame.seed}".encode()).digest()
            shift = int(digest[0]) % 60
            for y in range(40 + shift, height - 40, 28):
                draw.line([(40, y), (width - 40, y)], fill="#1E293B", width=1)
            draw.rectangle([(48, 48), (width - 48, height - 48)], outline=accent, width=4)
            draw.text((88, height // 2 - 20), prompt[:72], fill=ink)
            img.save(out_path, format="PNG")
            req_id = f"offline_img_{digest.hex()[:12]}"
            return req_id, self.simulated_cost_usd, out_path

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_image",
            estimated_usd=self.simulated_cost_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="image",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )

    def generate_video(
        self,
        prompt: str,
        *,
        image_path: Path | None,
        style_frame: StyleFrame,
        out_path: Path,
        width: int,
        height: int,
        duration_s: float,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> GeneratedAsset:
        model = "deterministic-i2v"
        lic = check_commercial_license(self.name, model)
        if image_path is None:
            image_path = out_path.with_suffix(".png")
            self.generate_image(
                prompt,
                style_frame=style_frame,
                out_path=image_path,
                width=width,
                height=height,
                budget=budget,
                cost_log=cost_log,
                idempotency_key=f"{idempotency_key}:still",
            )

        def _call() -> tuple[str, float, Path]:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(image_path.read_bytes())
            req_id = f"offline_vid_{hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]}"
            return req_id, self.simulated_cost_usd, out_path

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=model,
            operation="director_i2v",
            estimated_usd=self.simulated_cost_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return GeneratedAsset(
            path=path,
            kind="video",
            provider=self.name,
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            style_frame_name=style_frame.name,
        )


def resolve_media_provider(
    settings: Settings,
    *,
    preferences: list[str],
    tenant_id: str | None = None,
    allow_colab: bool = False,
    offline_fixture: bool = False,
) -> PremiumGenerator:
    """Resolve the first configured, allowed swappable premium provider (defaults to paid fal over free tiers)."""
    if offline_fixture:
        return OfflineFixtureMediaProvider()

    for pref in preferences:
        p = pref.strip().lower()
        if p == "fal":
            key = settings.fal_api_key.strip() or os.environ.get("FAL_KEY", "").strip()
            if key:
                return FalPremiumProvider(key)
        elif p == "higgsfield":
            kid = settings.higgsfield_api_key_id.strip() or os.environ.get("HIGGSFIELD_API_KEY_ID", "").strip()
            sec = settings.higgsfield_api_key_secret.strip() or os.environ.get("HIGGSFIELD_API_KEY_SECRET", "").strip()
            if kid and sec:
                return HiggsfieldProvider(kid, sec)
        elif p == "gemini":
            gkey = settings.gemini_api_key.strip() or os.environ.get("GEMINI_API_KEY", "").strip()
            if gkey:
                return GeminiImageProvider(gkey)
        elif p == "colab" and allow_colab:
            colab = ColabGpuProvider(settings, tenant_id=tenant_id)
            colab._assert_owner_access()
            return colab

    return OfflineFixtureMediaProvider()
