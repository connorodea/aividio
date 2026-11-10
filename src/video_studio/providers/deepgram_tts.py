"""Deepgram Aura text-to-speech adapter (REST `POST /v1/speak`). The backup voice when Fish Audio fails.

Docs: https://developers.deepgram.com/reference/text-to-speech/speak-request. Auth is `Authorization: Token <key>`.
Aura voices are models: `aura-2-<name>-<language>` (Aura-2) or `aura-<name>-<language>` (Aura-1). The request asks for
16-bit WAV at 24 kHz, the same format the Fish adapter writes, so the two are interchangeable downstream.
"""

import math
import re
from pathlib import Path

import httpx

from video_studio.providers.base import ProviderError
from video_studio.providers.wav import save_wav_response

SPEAK_URL = "https://api.deepgram.com/v1/speak"
DEFAULT_MODEL = "aura-2-thalia-en"
MAX_AUDIO_BYTES = 16 * 1024 * 1024
SAMPLE_RATE = 24000
# Aura voice names: aura-2-thalia-en, aura-asteria-en, aura-2-sirio-es. Anything else is refused before a request.
MODEL_PATTERN = re.compile(r"^aura(?:-2)?-[a-z]+-(?:en|es|de|nl|fr|it|ja)$")


class DeepgramTTS:
    """Mono 16-bit WAV at 24 kHz. `voice` reports the Aura model so the job record names the voice used."""

    name = "deepgram"

    def __init__(self, api_key: str, *, model: str = DEFAULT_MODEL, speed: float = 1.0, client=None):
        self._api_key = api_key
        self.model = model
        self.voice = model
        self.speed = speed
        self._client = client

    def synthesize(self, text: str, out_path: Path) -> Path:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("deepgram: refusing to synthesize empty text", retryable=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ProviderError("deepgram: text is not valid Unicode", retryable=False) from exc
        if not self._api_key:
            raise ProviderError("deepgram: API key is not set", retryable=False)
        if not isinstance(self.model, str) or not MODEL_PATTERN.match(self.model):
            raise ProviderError("deepgram: unsupported voice model", retryable=False)
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, (float, int))
            or not math.isfinite(self.speed)
            or not 0.5 <= self.speed <= 2.0
        ):
            raise ProviderError("deepgram: speed must be between 0.5 and 2.0", retryable=False)

        params = {"model": self.model, "encoding": "linear16", "container": "wav", "sample_rate": SAMPLE_RATE}
        if self.speed != 1.0:
            params["speed"] = self.speed
        client = self._client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False)
        data = bytearray()
        try:
            with client.stream(
                "POST",
                SPEAK_URL,
                params=params,
                headers={"Authorization": f"Token {self._api_key}"},
                json={"text": text},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ProviderError(f"deepgram: HTTP {response.status_code}", retryable=False)
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                        raise ProviderError("deepgram: audio response too large", retryable=False)
                    data.extend(chunk)
        except httpx.HTTPError as exc:
            raise ProviderError("deepgram: request failed", retryable=False) from exc
        finally:
            if self._client is None:
                client.close()
        return save_wav_response(data, out_path, "deepgram", rate=SAMPLE_RATE)
