"""ElevenLabs text-to-speech adapter (REST `/v1/text-to-speech/{voice_id}` and `/v1/voices`).

Requests raw 24 kHz 16-bit mono PCM (`output_format=pcm_24000`) and wraps it into a canonical
RIFF/WAVE container validated by `save_wav_response`. Also accepts a pre-framed WAV response.
"""

from __future__ import annotations

import io
import logging
import math
import re
import wave
from pathlib import Path
from typing import Any

import httpx

from video_studio.providers.base import ProviderError
from video_studio.providers.wav import save_wav_response

log = logging.getLogger(__name__)

API_BASE = "https://api.elevenlabs.io/v1"
DEFAULT_MODEL = "eleven_multilingual_v2"
SAMPLE_RATE = 24000
MAX_AUDIO_BYTES = 32 * 1024 * 1024
MIN_SPEED = 0.7
MAX_SPEED = 1.2
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,128}$")


def pcm_to_wav(pcm_bytes: bytes, *, sample_rate: int = SAMPLE_RATE, channels: int = 1, sampwidth: int = 2) -> bytearray:
    """Wrap raw little-endian 16-bit PCM bytes into a canonical RIFF WAV container."""
    if not pcm_bytes or len(pcm_bytes) % (channels * sampwidth) != 0:
        raise ProviderError("elevenlabs tts: invalid PCM audio response", retryable=False)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return bytearray(buf.getvalue())


def list_elevenlabs_voices(
    api_key: str,
    *,
    include_private: bool = False,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Fetch available voices from ElevenLabs (`GET /v1/voices`).

    By default (`include_private=False`), only shared ``premade`` catalog voices are returned so
    account-private cloned/generated voices are never exposed across tenants.
    """
    if not api_key or not api_key.strip():
        raise ProviderError("elevenlabs tts: VS_ELEVENLABS_API_KEY is not set", retryable=False)
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False)
    try:
        response = http.get(
            f"{API_BASE}/voices",
            headers={"xi-api-key": api_key.strip()},
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise ProviderError("elevenlabs tts: voice listing failed", retryable=True) from exc
    finally:
        if owns_client:
            http.close()

    if response.status_code != 200:
        retryable = response.status_code == 429 or response.status_code >= 500
        raise ProviderError(f"elevenlabs tts: HTTP {response.status_code}", retryable=retryable)
    try:
        payload = response.json()
        raw_voices = payload.get("voices")
    except (ValueError, AttributeError) as exc:
        raise ProviderError("elevenlabs tts: malformed voice list response", retryable=False) from exc
    if not isinstance(raw_voices, list):
        raise ProviderError("elevenlabs tts: malformed voice list response", retryable=False)

    voices: list[dict[str, Any]] = []
    for item in raw_voices:
        if not isinstance(item, dict):
            continue
        vid = item.get("voice_id")
        name = item.get("name")
        if not isinstance(vid, str) or not vid or not isinstance(name, str) or not name:
            continue
        category = str(item.get("category") or "").strip().lower()
        if not include_private and category != "premade":
            continue
        voices.append(
            {
                "voice_id": vid,
                "name": name,
                "category": category or None,
                "labels": item.get("labels") if isinstance(item.get("labels"), dict) else {},
                "preview_url": item.get("preview_url"),
                "provider": "elevenlabs",
            }
        )
    return voices


class ElevenLabsTTS:
    """Direct ElevenLabs narration adapter writing canonical 24 kHz mono 16-bit WAV."""

    name = "elevenlabs"

    def __init__(
        self,
        api_key: str,
        *,
        voice_id: str,
        model: str = DEFAULT_MODEL,
        stability: float = 0.5,
        similarity_boost: float = 0.75,
        style: float = 0.0,
        use_speaker_boost: bool = True,
        speed: float = 1.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        cleaned_voice = voice_id.strip() if isinstance(voice_id, str) else ""
        if cleaned_voice.startswith("elevenlabs:"):
            cleaned_voice = cleaned_voice[len("elevenlabs:") :]
        self.voice = cleaned_voice
        self.model = model
        self.stability = stability
        self.similarity_boost = similarity_boost
        self.style = style
        self.use_speaker_boost = use_speaker_boost
        self.speed = speed
        self._client = client
        self.last_request_id: str | None = None

    def list_voices(self) -> list[dict[str, Any]]:
        """List all voices accessible to the configured ElevenLabs key."""
        return list_elevenlabs_voices(self._api_key, client=self._client)

    def _check_request(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("elevenlabs tts: refusing to synthesize empty text", retryable=False)
        if not self._api_key or not self._api_key.strip():
            raise ProviderError("elevenlabs tts: VS_ELEVENLABS_API_KEY is not set", retryable=False)
        if not self.voice or not _VOICE_ID_RE.fullmatch(self.voice):
            raise ProviderError("elevenlabs tts: valid voice_id is required", retryable=False)
        if not isinstance(self.model, str) or not self.model.strip():
            raise ProviderError("elevenlabs tts: model must be a non-empty string", retryable=False)
        for field_name, val, lo, hi in (
            ("stability", self.stability, 0.0, 1.0),
            ("similarity_boost", self.similarity_boost, 0.0, 1.0),
            ("style", self.style, 0.0, 1.0),
            ("speed", self.speed, MIN_SPEED, MAX_SPEED),
        ):
            if (
                isinstance(val, bool)
                or not isinstance(val, int | float)
                or not math.isfinite(val)
                or not lo <= val <= hi
            ):
                raise ProviderError(
                    f"elevenlabs tts: {field_name} must be between {lo} and {hi}",
                    retryable=False,
                )

    def synthesize(self, text: str, out_path: Path) -> Path:
        self._check_request(text)
        body: dict[str, Any] = {
            "text": text,
            "model_id": self.model,
            "voice_settings": {
                "stability": float(self.stability),
                "similarity_boost": float(self.similarity_boost),
                "style": float(self.style),
                "use_speaker_boost": bool(self.use_speaker_boost),
                "speed": float(self.speed),
            },
        }
        owns_client = self._client is None
        client = self._client or httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0), follow_redirects=False)
        try:
            raw = self._post_with_retry(client, body)
        finally:
            if owns_client:
                client.close()

        if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
            wav_bytes = raw
        else:
            wav_bytes = pcm_to_wav(bytes(raw), sample_rate=SAMPLE_RATE)
        return save_wav_response(wav_bytes, out_path, "elevenlabs tts", rate=SAMPLE_RATE)

    def _post_with_retry(self, client: httpx.Client, body: dict[str, Any]) -> bytearray:
        self.last_request_id = None
        url = f"{API_BASE}/text-to-speech/{self.voice}"
        for attempt in range(2):
            data = bytearray()
            try:
                with client.stream(
                    "POST",
                    url,
                    params={"output_format": "pcm_24000"},
                    headers={"xi-api-key": self._api_key.strip(), "Accept": "application/octet-stream"},
                    json=body,
                    follow_redirects=False,
                ) as response:
                    status = response.status_code
                    if status in (429, 500, 502, 503, 504):
                        if attempt == 0:
                            continue
                        raise ProviderError(f"elevenlabs tts: HTTP {status}", retryable=True)
                    if status != 200:
                        raise ProviderError(f"elevenlabs tts: HTTP {status}", retryable=False)
                    req_id = response.headers.get("request-id") or response.headers.get("x-request-id")
                    if req_id and req_id.strip():
                        self.last_request_id = req_id.strip()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                            raise ProviderError("elevenlabs tts: audio response too large", retryable=False)
                        data.extend(chunk)
                return data
            except httpx.HTTPError as exc:
                raise ProviderError("elevenlabs tts: request failed", retryable=False) from exc
        raise ProviderError("elevenlabs tts: request failed after retry", retryable=True)
