"""Hosted fal.ai and Replicate TTS providers with commercial-license checks and consented reference speech.

Legacy Aividio profiles referenced F5-TTS, XTTS-v2, Parler-TTS, Tortoise, Kokoro, and Minimax Speech.
Video Studio enforces commercial-license rights on every hosted model:
- Non-commercial weights (`xtts-v2`, `f5-tts`, `coqui-xtts`) are refused by default and mapped to
  approved commercial alternatives (`chatterbox` MIT, `kokoro` Apache-2.0, `parler-tts` Apache-2.0,
  `speech-02-turbo` Commercial API).
- Reference-sample speech (`clone_and_speak`) requires an explicit verified consent attestation and
  a commercial-licensed model.
"""

from __future__ import annotations

import base64
import math
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio import ingest
from video_studio.audio import SAMPLE_RATE as CANONICAL_WAV_RATE
from video_studio.path_guard import PathGuardError, require_regular_file
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient, output_urls
from video_studio.providers.wav import save_wav_response
from video_studio.render import _ffmpeg

MAX_TTS_AUDIO_BYTES = 50 * 1024 * 1024
MAX_REF_AUDIO_BYTES = 20 * 1024 * 1024
HOSTED_SAMPLE_RATE = 24000


@dataclass(frozen=True)
class HostedTTSModelSpec:
    key: str
    provider: str
    model_id: str
    license: str
    commercial_use: bool
    supports_reference_audio: bool
    notes: str = ""

    def to_voice_entry(self) -> dict[str, Any]:
        return {
            "voice_id": self.key,
            "name": self.key.replace("-", " ").title(),
            "provider": self.provider,
            "model_id": self.model_id,
            "license": self.license,
            "commercial_use": self.commercial_use,
            "supports_cloning": self.supports_reference_audio,
        }


# Approved commercial-licensed fal.ai TTS models.
FAL_TTS_MODELS: dict[str, HostedTTSModelSpec] = {
    "kokoro": HostedTTSModelSpec(
        key="kokoro",
        provider="fal",
        model_id="fal-ai/kokoro/american-english",
        license="Apache-2.0",
        commercial_use=True,
        supports_reference_audio=False,
        notes="Fast Apache-2.0 Kokoro-82M speech synthesis on fal.ai.",
    ),
    "chatterbox": HostedTTSModelSpec(
        key="chatterbox",
        provider="fal",
        model_id="fal-ai/chatterbox/text-to-speech",
        license="MIT",
        commercial_use=True,
        supports_reference_audio=True,
        notes="MIT-licensed Resemble AI Chatterbox with zero-shot reference speech.",
    ),
    "minimax-speech": HostedTTSModelSpec(
        key="minimax-speech",
        provider="fal",
        model_id="fal-ai/minimax/speech-02-turbo",
        license="Commercial API",
        commercial_use=True,
        supports_reference_audio=False,
        notes="Commercial hosted MiniMax Speech-02 Turbo on fal.ai.",
    ),
}

# Approved commercial-licensed Replicate TTS models (community models pinned to immutable versions).
REPLICATE_TTS_MODELS: dict[str, HostedTTSModelSpec] = {
    "kokoro": HostedTTSModelSpec(
        key="kokoro",
        provider="replicate",
        model_id="jaaari/kokoro-82m:f559560eb822dc509045f3921a1921234918b91739db4bf3daab2169b71c7a13",
        license="Apache-2.0",
        commercial_use=True,
        supports_reference_audio=False,
        notes="Apache-2.0 Kokoro-82M hosted on Replicate (pinned community version).",
    ),
    "chatterbox": HostedTTSModelSpec(
        key="chatterbox",
        provider="replicate",
        model_id="resemble-ai/chatterbox",
        license="MIT",
        commercial_use=True,
        supports_reference_audio=True,
        notes="MIT-licensed Resemble AI Chatterbox with reference-audio voice transfer.",
    ),
    "parler-tts": HostedTTSModelSpec(
        key="parler-tts",
        provider="replicate",
        model_id="cjwbw/parler-tts:bf38249a8cc143b97b5108570d1c81b8321881dd91fe7837877e7dfa3a0fad27",
        license="Apache-2.0",
        commercial_use=True,
        supports_reference_audio=False,
        notes="Apache-2.0 Parler-TTS with free-form voice descriptions (pinned documented Replicate version).",
    ),
    "speech-02-turbo": HostedTTSModelSpec(
        key="speech-02-turbo",
        provider="replicate",
        model_id="minimax/speech-02-turbo",
        license="Commercial API",
        commercial_use=True,
        supports_reference_audio=False,
        notes="Commercial MiniMax Speech-02 Turbo on Replicate.",
    ),
}


@dataclass(frozen=True)
class LegacyPresetMapping:
    legacy_key: str
    commercial_allowed: bool
    reason: str
    approved_provider: str
    approved_model_key: str


# Policy table mapping legacy Aividio TTS presets to commercial-cleared equivalents.
LEGACY_TTS_PRESETS: dict[str, LegacyPresetMapping] = {
    "f5-tts": LegacyPresetMapping(
        legacy_key="f5-tts",
        commercial_allowed=False,
        reason="F5-TTS weights are CC-BY-NC-4.0 (non-commercial); use MIT-licensed Chatterbox instead",
        approved_provider="fal",
        approved_model_key="chatterbox",
    ),
    "fal-ai/f5-tts": LegacyPresetMapping(
        legacy_key="fal-ai/f5-tts",
        commercial_allowed=False,
        reason="F5-TTS weights are CC-BY-NC-4.0 (non-commercial); use MIT-licensed Chatterbox instead",
        approved_provider="fal",
        approved_model_key="chatterbox",
    ),
    "xtts-v2": LegacyPresetMapping(
        legacy_key="xtts-v2",
        commercial_allowed=False,
        reason="XTTS-v2 uses Coqui Public Model License (CPML, non-commercial); use MIT-licensed Chatterbox instead",
        approved_provider="replicate",
        approved_model_key="chatterbox",
    ),
    "coqui-xtts": LegacyPresetMapping(
        legacy_key="coqui-xtts",
        commercial_allowed=False,
        reason="Coqui XTTS is non-commercial (CPML); use MIT-licensed Chatterbox instead",
        approved_provider="replicate",
        approved_model_key="chatterbox",
    ),
    "tortoise-tts": LegacyPresetMapping(
        legacy_key="tortoise-tts",
        commercial_allowed=False,
        reason="Legacy Tortoise preset is retired in favor of Apache-2.0 Kokoro or MIT Chatterbox",
        approved_provider="replicate",
        approved_model_key="kokoro",
    ),
    "parler-tts": LegacyPresetMapping(
        legacy_key="parler-tts",
        commercial_allowed=True,
        reason="Parler-TTS weights are Apache-2.0 (commercial use permitted)",
        approved_provider="replicate",
        approved_model_key="parler-tts",
    ),
    "kokoro": LegacyPresetMapping(
        legacy_key="kokoro",
        commercial_allowed=True,
        reason="Kokoro-82M weights are Apache-2.0 (commercial use permitted)",
        approved_provider="fal",
        approved_model_key="kokoro",
    ),
    "speech-01-turbo": LegacyPresetMapping(
        legacy_key="speech-01-turbo",
        commercial_allowed=True,
        reason="Upgraded to commercial MiniMax Speech-02 Turbo",
        approved_provider="replicate",
        approved_model_key="speech-02-turbo",
    ),
}

_BLOCKED_SUBSTRINGS = ("xtts", "coqui", "f5-tts", "f5_tts", "tortoise")


def resolve_hosted_tts_target(
    provider: str,
    *,
    model: str | None,
    voice: str | None,
    default_model: str,
) -> tuple[str, str | None]:
    """Resolve `(model_key_or_id, effective_voice)` once for pricing, hashing, and dispatch.

    Catalog preset identifiers such as `fal:chatterbox` or `replicate:parler-tts` select that
    hosted model preset and clear `voice` so preset IDs are never forwarded as speaker names.
    """
    prefix = f"{provider}:"
    cleaned_voice = voice.strip() if isinstance(voice, str) else None
    if cleaned_voice == "":
        cleaned_voice = None
    if cleaned_voice is not None and cleaned_voice.startswith(prefix):
        cleaned_voice = cleaned_voice[len(prefix) :] or None
    catalog = FAL_TTS_MODELS if provider == "fal" else REPLICATE_TTS_MODELS
    cleaned_model = model.strip() if isinstance(model, str) and model.strip() else None
    if cleaned_model is None and cleaned_voice is not None and cleaned_voice.lower() in catalog:
        return cleaned_voice.lower(), None
    chosen_model = cleaned_model or default_model
    if cleaned_voice is not None and cleaned_voice.lower() == chosen_model.lower() and cleaned_voice.lower() in catalog:
        cleaned_voice = None
    return chosen_model, cleaned_voice


def resolve_legacy_tts_preset(
    preset: str,
    *,
    provider: str | None = None,
    allow_replacement: bool = False,
) -> HostedTTSModelSpec:
    """Resolve a legacy or current TTS preset, enforcing commercial-license policy.

    Raises `ProviderError` when a non-commercial preset is requested and `allow_replacement=False`.
    When `allow_replacement=True`, redirects to the approved commercial alternative.
    """
    raw = (preset or "").strip().lower()
    mapping = LEGACY_TTS_PRESETS.get(raw)
    if mapping is not None:
        if not mapping.commercial_allowed and not allow_replacement:
            raise ProviderError(
                f"hosted tts: model {preset!r} is disallowed ({mapping.reason})",
                retryable=False,
            )
        target_provider = provider or mapping.approved_provider
        catalog = FAL_TTS_MODELS if target_provider == "fal" else REPLICATE_TTS_MODELS
        spec = catalog.get(mapping.approved_model_key)
        if spec is not None:
            return spec
        if provider is not None:
            raise ProviderError(
                f"hosted tts: model {preset!r} is not supported on provider {provider!r}; "
                f"approved {provider!r} models: {', '.join(sorted(catalog))}",
                retryable=False,
            )
        fallback_catalog = FAL_TTS_MODELS if mapping.approved_provider == "fal" else REPLICATE_TTS_MODELS
        return fallback_catalog[mapping.approved_model_key]

    if any(token in raw for token in _BLOCKED_SUBSTRINGS):
        raise ProviderError(
            f"hosted tts: model {preset!r} is disallowed because its weights do not allow commercial use",
            retryable=False,
        )

    catalog = FAL_TTS_MODELS if provider == "fal" else REPLICATE_TTS_MODELS
    if raw in catalog:
        return catalog[raw]
    for spec in catalog.values():
        model_lower = spec.model_id.lower()
        base_slug = model_lower.split(":", 1)[0]
        if raw in (model_lower, base_slug):
            return spec
    raise ProviderError(
        f"hosted tts: unknown {provider or 'hosted'} model {preset!r}; approved models: {', '.join(sorted(catalog))}",
        retryable=False,
    )


def _require_consent(consent_attestation: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(consent_attestation, dict):
        raise ProviderError(
            "hosted tts: reference-audio speech requires a consent_attestation dict (who, when, scope, confirmed=True)",
            retryable=False,
        )
    if consent_attestation.get("confirmed") is not True:
        raise ProviderError("hosted tts: consent_attestation.confirmed must be True", retryable=False)
    for key in ("who", "when", "scope"):
        val = consent_attestation.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ProviderError(f"hosted tts: consent_attestation.{key} is required", retryable=False)
    return dict(consent_attestation)


def _reference_data_uri(
    reference_audio: Path,
    *,
    allowed_root: Path | None = None,
    expected_sha256: str | None = None,
) -> str:
    try:
        path = require_regular_file(
            reference_audio,
            allowed_root=allowed_root,
            max_bytes=MAX_REF_AUDIO_BYTES,
            label="hosted tts reference audio",
        )
    except PathGuardError as exc:
        raise ProviderError(f"hosted tts: {exc}", retryable=False) from exc
    raw_bytes = path.read_bytes()
    if expected_sha256 is not None:
        import hashlib

        actual = hashlib.sha256(raw_bytes).hexdigest()
        if actual != expected_sha256:
            raise ProviderError("hosted tts: reference audio failed SHA-256 integrity check", retryable=False)
    try:
        family = ingest.sniff_audio(path)
    except ingest.UploadRejected as exc:
        raise ProviderError(f"hosted tts: invalid reference audio: {exc}", retryable=False) from exc
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "mov": "audio/mp4", "flac": "audio/flac"}.get(
        family, "application/octet-stream"
    )
    return f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}"


def _normalize_downloaded_audio(raw_path: Path, out_path: Path, label: str, *, rate: int = HOSTED_SAMPLE_RATE) -> Path:
    """Validate and convert downloaded provider audio (WAV/MP3/M4A) to canonical mono 16-bit WAV."""
    data = bytearray(raw_path.read_bytes())
    try:
        return save_wav_response(data, out_path, label, rate=rate)
    except ProviderError:
        pass
    try:
        family = ingest.sniff_audio(raw_path)
    except ingest.UploadRejected as exc:
        raise ProviderError(f"{label}: returned unreadable audio ({exc})", retryable=False) from exc
    demuxer = ingest.AUDIO_FAMILY_DEMUXERS[family]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-i",
        str(raw_path),
        "-ac",
        "1",
        "-ar",
        str(rate or CANONICAL_WAV_RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(out_path),
    ]
    try:
        proc = run_bounded(cmd, timeout=120)
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
        raise ProviderError(f"{label}: audio conversion failed: {exc}", retryable=True) from exc
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 44:
        out_path.unlink(missing_ok=True)
        raise ProviderError(f"{label}: audio conversion failed", retryable=False)
    return out_path


def _extract_fal_audio_url(result: dict[str, Any]) -> str:
    for key in ("audio_url", "audio", "output"):
        val = result.get(key)
        if isinstance(val, dict) and isinstance(val.get("url"), str) and val["url"]:
            return val["url"]
        if isinstance(val, str) and val:
            return val
    url = result.get("url")
    if isinstance(url, str) and url:
        return url
    raise ProviderError(f"fal tts: response missing audio URL (keys: {sorted(result.keys())})", retryable=False)


class FalTTS:
    """Commercial-licensed fal.ai TTS adapter with optional consented reference speech."""

    name = "fal"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "kokoro",
        voice: str | None = None,
        speed: float = 1.0,
        allow_legacy_replacement: bool = False,
        client: FalClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._spec = resolve_legacy_tts_preset(model, provider="fal", allow_replacement=allow_legacy_replacement)
        if self._spec.provider != "fal":
            raise ProviderError(
                f"fal tts: model {model!r} belongs to provider {self._spec.provider!r}, not 'fal'",
                retryable=False,
            )
        self.spec = self._spec
        self.model = self._spec.model_id
        self.voice = voice
        self.speed = speed
        self._client = client
        self.last_request_id: str | None = None

    def list_voices(self) -> list[dict[str, Any]]:
        """List approved commercial fal.ai TTS models."""
        return [spec.to_voice_entry() for spec in FAL_TTS_MODELS.values()]

    def _check_common(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("fal tts: refusing to synthesize empty text", retryable=False)
        if not self._api_key and self._client is None:
            raise ProviderError("fal tts: VS_FAL_API_KEY is not set", retryable=False)
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, int | float)
            or not math.isfinite(self.speed)
            or not 0.5 <= self.speed <= 2.0
        ):
            raise ProviderError("fal tts: speed must be between 0.5 and 2.0", retryable=False)

    def _build_payload(self, text: str, *, reference_uri: str | None = None) -> dict[str, Any]:
        if self._spec.key == "chatterbox":
            payload: dict[str, Any] = {"text": text}
            if reference_uri is not None:
                payload["audio_url"] = reference_uri
            return payload
        if self._spec.key == "kokoro":
            payload = {"prompt": text, "speed": float(self.speed)}
            if self.voice:
                payload["voice"] = self.voice
            return payload
        if self._spec.key == "minimax-speech":
            voice_setting: dict[str, Any] = {"speed": float(self.speed)}
            if self.voice:
                voice_setting["voice_id"] = self.voice
            return {"text": text, "voice_setting": voice_setting}
        payload = {"text": text, "speed": float(self.speed)}
        if self.voice:
            payload["voice_id"] = self.voice
        return payload

    def synthesize(self, text: str, out_path: Path) -> Path:
        self._check_common(text)
        return self._run_and_save(self._spec.model_id, self._build_payload(text), out_path)

    def clone_and_speak(
        self,
        text: str,
        reference_audio: Path,
        out_path: Path,
        *,
        consent_attestation: dict[str, Any] | None,
    ) -> Path:
        """Speak text matching a consented reference sample using an approved commercial fal model."""
        self._check_common(text)
        _require_consent(consent_attestation)
        spec = self._spec
        if not spec.supports_reference_audio:
            spec = FAL_TTS_MODELS["chatterbox"]
        ref_uri = _reference_data_uri(reference_audio)
        payload = {"text": text, "audio_url": ref_uri}
        return self._run_and_save(spec.model_id, payload, out_path)

    def _run_and_save(self, model_id: str, payload: dict[str, Any], out_path: Path) -> Path:
        self.last_request_id = None
        owns = self._client is None
        client = self._client or FalClient(self._api_key)

        def _capture_submit(submit: dict[str, Any]) -> None:
            rid = submit.get("request_id") if isinstance(submit, dict) else None
            if isinstance(rid, str) and rid.strip():
                self.last_request_id = rid.strip()

        try:
            try:
                result = client.run(model_id, payload, on_submitted=_capture_submit)
            except TypeError:
                result = client.run(model_id, payload)
            if self.last_request_id is None and isinstance(result, dict):
                rid = result.get("request_id")
                if isinstance(rid, str) and rid.strip():
                    self.last_request_id = rid.strip()
            audio_url = _extract_fal_audio_url(result)
            with tempfile.TemporaryDirectory(prefix="vs-fal-tts-") as scratch:
                raw_path = Path(scratch) / "raw.bin"
                client.download(audio_url, raw_path, MAX_TTS_AUDIO_BYTES)
                return _normalize_downloaded_audio(raw_path, out_path, "fal tts")
        finally:
            if owns:
                client.close()


class ReplicateTTS:
    """Commercial-licensed Replicate TTS adapter with optional consented reference speech."""

    name = "replicate"

    def __init__(
        self,
        api_token: str,
        *,
        model: str = "kokoro",
        voice: str | None = None,
        speed: float = 1.0,
        allow_legacy_replacement: bool = False,
        client: ReplicateClient | None = None,
    ) -> None:
        self._api_token = api_token
        self._spec = resolve_legacy_tts_preset(model, provider="replicate", allow_replacement=allow_legacy_replacement)
        if self._spec.provider != "replicate":
            raise ProviderError(
                f"replicate tts: model {model!r} belongs to provider {self._spec.provider!r}, not 'replicate'",
                retryable=False,
            )
        self.spec = self._spec
        self.model = self._spec.model_id
        self.voice = voice
        self.speed = speed
        self._client = client
        self.last_request_id: str | None = None

    def list_voices(self) -> list[dict[str, Any]]:
        """List approved commercial Replicate TTS models."""
        return [spec.to_voice_entry() for spec in REPLICATE_TTS_MODELS.values()]

    def _check_common(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("replicate tts: refusing to synthesize empty text", retryable=False)
        if not self._api_token and self._client is None:
            raise ProviderError("replicate tts: VS_REPLICATE_API_TOKEN is not set", retryable=False)
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, int | float)
            or not math.isfinite(self.speed)
            or not 0.5 <= self.speed <= 2.0
        ):
            raise ProviderError("replicate tts: speed must be between 0.5 and 2.0", retryable=False)

    def _build_payload(self, text: str) -> dict[str, Any]:
        if self._spec.key == "parler-tts":
            return {
                "prompt": text,
                "description": self.voice or "A calm, clear, and professional narrator voice.",
            }
        if self._spec.key == "kokoro":
            payload: dict[str, Any] = {"text": text, "speed": float(self.speed)}
            if self.voice:
                payload["voice"] = self.voice
            return payload
        if self._spec.key == "speech-02-turbo":
            payload = {"text": text, "speed": float(self.speed)}
            if self.voice:
                payload["voice_id"] = self.voice
            return payload
        return {"prompt": text}

    def synthesize(self, text: str, out_path: Path) -> Path:
        self._check_common(text)
        return self._run_and_save(self._spec.model_id, self._build_payload(text), out_path)

    def clone_and_speak(
        self,
        text: str,
        reference_audio: Path,
        out_path: Path,
        *,
        consent_attestation: dict[str, Any] | None,
        language: str = "en",
        allowed_root: Path | None = None,
        expected_sha256: str | None = None,
    ) -> Path:
        """Speak text matching a consented reference sample using an approved commercial Replicate model."""
        self._check_common(text)
        _require_consent(consent_attestation)
        spec = self._spec
        if not spec.supports_reference_audio:
            spec = REPLICATE_TTS_MODELS["chatterbox"]
        ref_uri = _reference_data_uri(
            reference_audio,
            allowed_root=allowed_root,
            expected_sha256=expected_sha256,
        )
        payload = {"prompt": text, "audio_prompt": ref_uri, "language": language}
        return self._run_and_save(spec.model_id, payload, out_path)

    def _run_and_save(self, model_id: str, payload: dict[str, Any], out_path: Path) -> Path:
        self.last_request_id = None
        owns = self._client is None
        client = self._client or ReplicateClient(self._api_token)

        def _capture_prediction(pred: dict[str, Any]) -> None:
            pid = pred.get("id") if isinstance(pred, dict) else None
            if isinstance(pid, str) and pid.strip():
                self.last_request_id = pid.strip()

        try:
            try:
                output = client.run(model_id, payload, on_prediction_created=_capture_prediction)
            except TypeError:
                output = client.run(model_id, payload)
            urls = output_urls(output)
            if not urls:
                raise ProviderError("replicate tts: returned no audio URL", retryable=False)
            with tempfile.TemporaryDirectory(prefix="vs-rep-tts-") as scratch:
                raw_path = Path(scratch) / "raw.bin"
                client.download(urls[0], raw_path, MAX_TTS_AUDIO_BYTES)
                return _normalize_downloaded_audio(raw_path, out_path, "replicate tts")
        finally:
            if owns:
                client.close()
