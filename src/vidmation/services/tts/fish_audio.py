"""Fish Audio narration through the provider's HTTP API."""

from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import httpx

from vidmation.config.profiles import VoiceConfig
from vidmation.services.tts.base import TTSProvider
from vidmation.utils.ffmpeg import FFmpegError, probe

if TYPE_CHECKING:
    from vidmation.config.settings import Settings

MAX_AUDIO_BYTES = 128 * 1024 * 1024


class FishAudioTTS(TTSProvider):
    """Request speech in the target format and publish only validated audio."""

    def __init__(self, settings: Settings | None = None, *, transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(settings=settings)
        if not self.settings.fish_audio_api_key.get_secret_value().strip():
            raise ValueError("Set VIDMATION_FISH_AUDIO_API_KEY to use Fish Audio.")
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://api.fish.audio",
            headers={"Authorization": f"Bearer {self.settings.fish_audio_api_key.get_secret_value().strip()}"},
            timeout=httpx.Timeout(90, connect=10),
            transport=self._transport,
        )

    def synthesize(self, text: str, voice_config: VoiceConfig, output_path: Path) -> tuple[Path, float]:
        if not text.strip():
            raise ValueError("Fish Audio requires narration text.")
        audio_format = output_path.suffix.lower().lstrip(".") or "mp3"
        if audio_format not in {"mp3", "wav"}:
            raise ValueError("Fish Audio output must use .mp3 or .wav.")
        if not 0.5 <= voice_config.speed <= 2.0:
            raise ValueError("Fish Audio speech speed must be between 0.5 and 2.0.")

        request = {"text": text, "format": audio_format, "prosody": {"speed": voice_config.speed}}
        reference_id = voice_config.voice_id or self.settings.fish_audio_reference_id
        if reference_id:
            request["reference_id"] = reference_id

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".fish-audio-", dir=output_path.parent) as work:
            pending = Path(work) / f"speech.{audio_format}"
            try:
                with (
                    self._client() as client,
                    client.stream(
                        "POST", "/v1/tts", json=request, headers={"model": self.settings.fish_audio_model}
                    ) as response,
                ):
                    _require_success(response)
                    written = 0
                    with pending.open("wb") as audio:
                        for chunk in response.iter_bytes():
                            written += len(chunk)
                            if written > MAX_AUDIO_BYTES:
                                raise RuntimeError("Fish Audio response exceeded the audio size limit.")
                            audio.write(chunk)
            except httpx.RequestError:
                raise RuntimeError("Fish Audio request failed. Check the connection and try again.") from None
            duration = _duration(pending, audio_format)
            pending.replace(output_path)
        return output_path, duration

    def list_voices(self) -> list[dict]:
        """Return the first page of licensed voices in the public library."""
        try:
            with self._client() as client:
                response = client.get("/model", params={"licensed": "true", "page_size": 50})
                _require_success(response)
                items = response.json()["items"]
        except httpx.RequestError:
            raise RuntimeError("Fish Audio voice listing failed. Check the connection and try again.") from None
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("Fish Audio returned an invalid voice list.") from None
        if not isinstance(items, list):
            raise RuntimeError("Fish Audio returned an invalid voice list.")
        return [
            {"voice_id": item["_id"], "name": item["title"]}
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("_id"), str)
            and isinstance(item.get("title"), str)
            and item["_id"]
            and item["title"]
        ]


def _require_success(response: httpx.Response) -> None:
    if not response.is_success:
        raise RuntimeError(f"Fish Audio returned HTTP {response.status_code}.")


def _duration(path: Path, audio_format: str) -> float:
    with path.open("rb") as audio:
        header = audio.read(12)
    if audio_format == "wav":
        signature_matches = header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    else:
        signature_matches = header.startswith(b"ID3") or (
            len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0
        )
    if not signature_matches:
        raise RuntimeError("Fish Audio returned invalid audio.")
    try:
        media = probe(path)
        info = media["format"]
        duration = float(info["duration"])
        if info["format_name"] != audio_format or not any(s["codec_type"] == "audio" for s in media["streams"]):
            raise ValueError("Unexpected format")
    except (FFmpegError, KeyError, TypeError, ValueError):
        raise RuntimeError("Fish Audio returned invalid audio.") from None
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("Fish Audio returned invalid audio.")
    return duration
