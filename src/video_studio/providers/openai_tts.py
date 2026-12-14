"""OpenAI text-to-speech adapter (REST `POST /v1/audio/speech`).

Writes canonical mono 16-bit PCM WAV at 24 kHz using `save_wav_response` so outputs
are interchangeable with Fish Audio, Deepgram, and Kokoro downstream.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import httpx

from video_studio.providers.base import ProviderError
from video_studio.providers.wav import save_wav_response

log = logging.getLogger(__name__)

SPEECH_URL = "https://api.openai.com/v1/audio/speech"
DEFAULT_MODEL = "tts-1-hd"
DEFAULT_VOICE = "nova"
SAMPLE_RATE = 24000
MAX_AUDIO_BYTES = 32 * 1024 * 1024

MODELS = frozenset({"tts-1", "tts-1-hd", "gpt-4o-mini-tts"})
# Model-specific OpenAI voice catalogs (per OpenAI TTS API documentation).
# `tts-1` and `tts-1-hd` support 9 voices; `gpt-4o-mini-tts` adds `ballad` and `verse`.
CLASSIC_TTS_VOICES: tuple[str, ...] = (
    "alloy",
    "ash",
    "coral",
    "echo",
    "fable",
    "onyx",
    "nova",
    "sage",
    "shimmer",
)
GPT4O_MINI_TTS_VOICES: tuple[str, ...] = (
    "alloy",
    "ash",
    "ballad",
    "coral",
    "echo",
    "fable",
    "onyx",
    "nova",
    "sage",
    "shimmer",
    "verse",
)
OPENAI_VOICES: tuple[str, ...] = GPT4O_MINI_TTS_VOICES
MODEL_VOICES: dict[str, tuple[str, ...]] = {
    "tts-1": CLASSIC_TTS_VOICES,
    "tts-1-hd": CLASSIC_TTS_VOICES,
    "gpt-4o-mini-tts": GPT4O_MINI_TTS_VOICES,
}


def voices_for_model(model: str = DEFAULT_MODEL) -> tuple[str, ...]:
    """Return the exact OpenAI TTS voice IDs supported by `model`."""
    cleaned = (model or DEFAULT_MODEL).strip()
    voices = MODEL_VOICES.get(cleaned)
    if voices is None:
        raise ProviderError(f"openai tts: unsupported model {model!r}", retryable=False)
    return voices


def list_openai_voices(*, model: str = DEFAULT_MODEL) -> list[dict[str, Any]]:
    """Return the model-specific catalog of OpenAI TTS voices."""
    allowed = voices_for_model(model)
    return [
        {
            "voice_id": voice,
            "name": voice.title(),
            "provider": "openai",
            "model": model,
            "license": "Commercial API (OpenAI Audio Speech)",
        }
        for voice in allowed
    ]


class OpenAITTS:
    """Direct OpenAI narration adapter writing canonical 24 kHz mono 16-bit WAV."""

    name = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        voice: str | None = None,
        model: str = DEFAULT_MODEL,
        speed: float = 1.0,
        instructions: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self.voice = self._resolve_voice(voice)
        self.model = model
        self.speed = speed
        self.instructions = instructions
        self._client = client
        self.last_request_id: str | None = None

    @staticmethod
    def _resolve_voice(voice: str | None) -> str:
        if voice is None or not voice.strip():
            return DEFAULT_VOICE
        cleaned = voice.strip().lower()
        if cleaned.startswith("openai:"):
            cleaned = cleaned[len("openai:") :]
        return cleaned

    def list_voices(self) -> list[dict[str, Any]]:
        """Return available OpenAI TTS voices."""
        return list_openai_voices(model=self.model)

    def _check_request(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("openai tts: refusing to synthesize empty text", retryable=False)
        if not self._api_key or not self._api_key.strip():
            raise ProviderError("openai tts: VS_OPENAI_API_KEY is not set", retryable=False)
        if not isinstance(self.model, str) or self.model not in MODELS:
            raise ProviderError(f"openai tts: unsupported model {self.model!r}", retryable=False)
        allowed_voices = voices_for_model(self.model)
        if not isinstance(self.voice, str) or self.voice not in allowed_voices:
            raise ProviderError(
                f"openai tts: unsupported voice {self.voice!r} for model {self.model!r}; "
                f"choose one of {', '.join(allowed_voices)}",
                retryable=False,
            )
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, int | float)
            or not math.isfinite(self.speed)
            or not 0.25 <= self.speed <= 4.0
        ):
            raise ProviderError("openai tts: speed must be between 0.25 and 4.0", retryable=False)

    def synthesize(self, text: str, out_path: Path) -> Path:
        self._check_request(text)
        body: dict[str, Any] = {
            "model": self.model,
            "voice": self.voice,
            "input": text,
            "speed": float(self.speed),
            "response_format": "wav",
        }
        if self.instructions and self.model == "gpt-4o-mini-tts":
            body["instructions"] = self.instructions

        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0), follow_redirects=False)
        try:
            data = self._post_with_retry(client, body)
        finally:
            if owns_client:
                client.close()
        return save_wav_response(data, out_path, "openai tts", rate=SAMPLE_RATE)

    def _post_with_retry(self, client: httpx.Client, body: dict[str, Any]) -> bytearray:
        self.last_request_id = None
        for attempt in range(2):
            data = bytearray()
            try:
                with client.stream(
                    "POST",
                    SPEECH_URL,
                    headers={"Authorization": f"Bearer {self._api_key.strip()}"},
                    json=body,
                    follow_redirects=False,
                ) as response:
                    status = response.status_code
                    if status in (429, 500, 502, 503, 504):
                        if attempt == 0:
                            continue
                        raise ProviderError(f"openai tts: HTTP {status}", retryable=True)
                    if status != 200:
                        raise ProviderError(f"openai tts: HTTP {status}", retryable=False)
                    req_id = response.headers.get("x-request-id") or response.headers.get("request-id")
                    if req_id and req_id.strip():
                        self.last_request_id = req_id.strip()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                            raise ProviderError("openai tts: audio response too large", retryable=False)
                        data.extend(chunk)
                return data
            except httpx.HTTPError as exc:
                raise ProviderError("openai tts: request failed", retryable=False) from exc
        raise ProviderError("openai tts: request failed after retry", retryable=True)
