"""Offline tests for G58 (Fish Audio free-tier reference voices, licensed discovery, channel fallback)."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path

import httpx
import pytest

from video_studio.providers.base import ProviderError
from video_studio.providers.fish_audio_tts import (
    MODELS as FISH_MODELS,
)
from video_studio.providers.fish_audio_tts import (
    FishAudioTTS,
    fish_voice_id_of,
    list_licensed_voices,
    resolve_fish_voice,
)


def _wav_bytes(frames: int = 240, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * frames)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# G58: Fish Audio free-tier model, licensed discovery, channel fallback
# ---------------------------------------------------------------------------


def test_g58_fish_audio_supports_free_s3_model_and_channel_prefix(tmp_path: Path):
    assert "s3-pro-free" in FISH_MODELS
    assert "s3-pro" not in FISH_MODELS
    assert fish_voice_id_of("fish:ref-123") == "ref-123"
    assert resolve_fish_voice("fish:chan-ref", "server-ref") == "chan-ref"
    assert resolve_fish_voice(None, "server-ref") == "server-ref"
    assert resolve_fish_voice("", "") is None

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_wav_bytes())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tts = FishAudioTTS("fish-key", voice="fish:ref-abc", model="s3-pro-free", speed=1.1, client=client)
        out = tts.synthesize("Narrate this.", tmp_path / "out.wav")

    assert out.is_file()
    assert seen[0].headers["model"] == "s3-pro-free"
    assert json.loads(seen[0].content)["reference_id"] == "ref-abc"


def test_g58_fish_audio_lists_licensed_voices_and_filters_invalid():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/model"
        assert dict(request.url.params) == {"licensed": "true", "page_size": "25"}
        assert request.headers["authorization"] == "Bearer fish-key"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"_id": "v1", "title": "Studio Narrator"},
                    {"_id": "", "title": "Empty ID"},
                    {"title": "Missing ID"},
                    {"_id": "v2", "title": "Calm Explainer"},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        voices = list_licensed_voices("fish-key", page_size=25, client=client)
        via_instance = FishAudioTTS("fish-key", client=client).list_voices(page_size=25)

    expected = [
        {"voice_id": "v1", "name": "Studio Narrator", "provider": "fish_audio", "licensed": True},
        {"voice_id": "v2", "name": "Calm Explainer", "provider": "fish_audio", "licensed": True},
    ]
    assert voices == expected
    assert via_instance == expected


def test_g58_fish_audio_voice_listing_errors():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503, text="busy"))) as client:
        with pytest.raises(ProviderError, match="HTTP 503") as exc:
            list_licensed_voices("fish-key", client=client)
        assert exc.value.retryable is True

    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"bad": 1}))) as client:
        with pytest.raises(ProviderError, match="invalid voice list"):
            list_licensed_voices("fish-key", client=client)
