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


def test_r4_f12_renderspec_normalizes_prompt_once_before_pricing_hashing_and_sending(tmp_path: Path, monkeypatch):
    """Round 4 Finding #12: leading/trailing whitespace is stripped once before pricing, hashing, and sending,
    with character-counted (Deepgram) and UTF-8 byte-counted (Fish Audio) estimates matching the sent payload."""
    from video_studio.config import Settings
    from video_studio.provider_materialize import (
        compute_content_hash,
        estimate_provider_cost_usd,
        materialize_provider_clip,
    )
    from video_studio.providers.budget import CostBudget
    from video_studio.providers.deepgram_tts import DeepgramTTS
    from video_studio.render_spec import ProviderRef

    cfg = Settings(_env_file=None, deepgram_api_key="dg-key", fish_api_key="fish-key")

    # 1. Character-counted (Deepgram) and UTF-8 byte-counted (Fish Audio) estimates ignore stripped padding.
    clean_text = "café " * 30
    clean_text = clean_text.strip()
    padded_text = f"   {clean_text}   "
    assert len(clean_text.encode("utf-8")) > len(clean_text)

    dg_clean = ProviderRef(kind="tts", name="deepgram", prompt=clean_text)
    dg_padded = ProviderRef(kind="tts", name="deepgram", prompt=padded_text)
    assert estimate_provider_cost_usd("tts", dg_padded, cfg) == estimate_provider_cost_usd("tts", dg_clean, cfg)
    assert estimate_provider_cost_usd("tts", dg_padded, cfg) == pytest.approx(round(len(clean_text) * 0.000015, 6))

    fish_clean = ProviderRef(kind="tts", name="fish_audio", model="s2.1-pro", prompt=clean_text)
    fish_padded = ProviderRef(kind="tts", name="fish_audio", model="s2.1-pro", prompt=padded_text)
    assert estimate_provider_cost_usd("tts", fish_padded, cfg) == estimate_provider_cost_usd("tts", fish_clean, cfg)
    assert estimate_provider_cost_usd("tts", fish_padded, cfg) == pytest.approx(
        round(len(clean_text.encode("utf-8")) * 0.000015, 6)
    )
    assert estimate_provider_cost_usd("tts", fish_padded, cfg) > estimate_provider_cost_usd("tts", dg_padded, cfg)

    # 2. Content hash is identical for padded vs stripped prompts -> cache hit on second call; provider gets stripped.
    h_clean = compute_content_hash(
        dg_clean, tenant_id=None, clip_kind="audio", provider_kind="tts", width=1080, height=1920, duration_ms=1000
    )
    h_padded = compute_content_hash(
        dg_padded, tenant_id=None, clip_kind="audio", provider_kind="tts", width=1080, height=1920, duration_ms=1000
    )
    assert h_clean == h_padded

    sent_texts: list[str] = []
    wav = _wav_bytes()

    def fake_dg_synth(self, text: str, out: Path) -> Path:
        sent_texts.append(text)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(wav)
        return out

    monkeypatch.setattr(DeepgramTTS, "synthesize", fake_dg_synth)
    budget = CostBudget(max_usd=1.0)
    cache_dir = tmp_path / "cache"
    m1 = materialize_provider_clip(
        dg_padded,
        clip_kind="audio",
        dest_dir=tmp_path / "out1",
        dest_stem="dg1",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg,
        budget=budget,
        cache_dir=cache_dir,
    )
    m2 = materialize_provider_clip(
        dg_clean,
        clip_kind="audio",
        dest_dir=tmp_path / "out2",
        dest_stem="dg2",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg,
        budget=budget,
        cache_dir=cache_dir,
    )
    assert sent_texts == [clean_text]
    assert m1.cost_usd == pytest.approx(round(len(clean_text) * 0.000015, 6))
    assert m2.cached is True
    assert m2.cost_usd == 0.0
