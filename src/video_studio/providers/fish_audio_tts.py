"""Fish Audio Speak v1 TTS adapter. No account settings or runtime routing live here."""

import io
import math
import os
import tempfile
import wave
from pathlib import Path

import httpx

from video_studio.providers.base import ProviderError

SPEAK_URL = "https://api.fish.audio/v1/tts"
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MODELS = frozenset({"s1", "s2-pro", "s2.1-pro", "s2.1-pro-free", "drama-3"})


STREAMED_DATA_SIZE = 0xFFFFFF00
STREAMED_RIFF_SIZE = (STREAMED_DATA_SIZE + 36) & 0xFFFFFFFF  # 0xFFFFFF24


def _normalize_streamed_wav(data: bytearray) -> bytearray:
    """Rewrite Fish's streaming placeholder sizes in a canonical 44-byte header.

    Only the exact observed sentinel pair is touched. Any other header is returned
    unchanged so the normal wave validation still applies.
    """
    if len(data) < 44 or bytes(data[12:16]) != b"fmt " or bytes(data[36:40]) != b"data":
        return data
    riff_size = int.from_bytes(data[4:8], "little")
    data_size = int.from_bytes(data[40:44], "little")
    if (riff_size, data_size) != (STREAMED_RIFF_SIZE, STREAMED_DATA_SIZE):
        return data

    pcm_len = len(data) - 44
    if pcm_len == 0 or pcm_len % 2:
        raise ValueError("empty or odd-length streamed PCM")

    out = bytearray(data)
    out[4:8] = (36 + pcm_len).to_bytes(4, "little")
    out[40:44] = pcm_len.to_bytes(4, "little")
    return out


def _find_data_chunk(data: bytes) -> tuple[int, int] | None:
    """Return (offset, declared_size) of the first 'data' chunk, or None."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = bytes(data[offset : offset + 4])
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        if chunk_id == b"data":
            return offset, size
        offset += 8 + size + (size & 1)
    return None


class FishAudioTTS:
    """Generate a mono, 16-bit WAV with an optional voice reference.

    The default model is Fish Audio's free developer tier. Choosing another model
    is explicit: the API otherwise falls back silently to a paid model.
    """

    name = "fish_audio"

    def __init__(
        self, api_key: str, *, voice: str | None = None, model: str = "s2.1-pro-free", speed: float = 1.0, client=None
    ):
        self._api_key = api_key
        self.voice = voice
        self.model = model
        self.speed = speed
        self._client = client

    def synthesize(self, text: str, out_path: Path) -> Path:
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("fish audio: refusing to synthesize empty text", retryable=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ProviderError("fish audio: text is not valid Unicode", retryable=False) from exc
        if not self._api_key:
            raise ProviderError("fish audio: API key is not set", retryable=False)
        if self.voice is not None and (
            not isinstance(self.voice, str)
            or not self.voice
            or len(self.voice) > 128
            or not self.voice.isprintable()
            or any(char.isspace() for char in self.voice)
        ):
            raise ProviderError("fish audio: invalid voice reference ID", retryable=False)
        if not isinstance(self.model, str) or self.model not in MODELS:
            raise ProviderError("fish audio: unsupported model", retryable=False)
        if (
            isinstance(self.speed, bool)
            or not isinstance(self.speed, (float, int))
            or not math.isfinite(self.speed)
            or not 0.5 <= self.speed <= 2.0
        ):
            raise ProviderError("fish audio: speed must be between 0.5 and 2.0", retryable=False)

        body = {"text": text, "format": "wav", "sample_rate": 24000, "prosody": {"speed": self.speed}}
        if self.voice is not None:
            body["reference_id"] = self.voice
        client = self._client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False)
        data = bytearray()
        try:
            with client.stream(
                "POST",
                SPEAK_URL,
                headers={"Authorization": f"Bearer {self._api_key}", "model": self.model},
                json=body,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ProviderError(f"fish audio: HTTP {response.status_code}", retryable=False)
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > MAX_AUDIO_BYTES:
                        raise ProviderError("fish audio: audio response too large", retryable=False)
                    data.extend(chunk)
        except httpx.HTTPError as exc:
            raise ProviderError("fish audio: request failed; billing outcome may be unknown", retryable=False) from exc
        finally:
            if self._client is None:
                client.close()

        try:
            data = _normalize_streamed_wav(data)
            with wave.open(io.BytesIO(data), "rb") as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 24000):
                    raise ValueError("unexpected WAV format")
                frame_count = audio.getnframes()
                frames = audio.readframes(frame_count)
                if frame_count == 0 or len(frames) != frame_count * 2:
                    raise ValueError("empty or truncated WAV")
            found = _find_data_chunk(data)
            if found is None or found[1] != frame_count * 2:
                raise ValueError("declared data size is odd or mismatched")
        except (wave.Error, EOFError, ValueError) as exc:
            raise ProviderError("fish audio: invalid WAV response", retryable=False) from exc

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=out_path.parent, prefix=".fish-audio-", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
            os.replace(temporary, out_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return out_path
