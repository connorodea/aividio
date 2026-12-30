"""Offline tests for G65 (Pixabay still images) and RenderSpec provider materialization cache keying."""

from __future__ import annotations

import io
import struct
import wave
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.providers.base import ProviderError
from video_studio.providers.pixabay import PixabayImageProvider, PixabayMediaProvider


def _png_bytes(width: int = 32, height: int = 32, color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# G65: Pixabay still images
# ---------------------------------------------------------------------------


def test_g65_pixabay_search_images_and_fetch_still_with_attribution(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    img_bytes = _png_bytes(64, 96)
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.path == "/api/":
            assert request.url.params["image_type"] == "photo"
            assert request.url.params["safesearch"] == "true"
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "id": 9001,
                            "pageURL": "https://pixabay.com/photos/mountain-9001/",
                            "largeImageURL": "https://cdn.pixabay.com/photo/mountain_9001.png",
                            "imageWidth": 1080,
                            "imageHeight": 1920,
                            "user": "alpinist",
                        },
                        {
                            "id": 9002,
                            "pageURL": "https://pixabay.com/photos/lake-9002/",
                            "largeImageURL": "https://cdn.pixabay.com/photo/lake_9002.png",
                            "imageWidth": 1920,
                            "imageHeight": 1080,
                            "user": "lakelover",
                        },
                    ]
                },
            )
        if str(request.url).endswith("mountain_9001.png"):
            return httpx.Response(200, content=img_bytes)
        raise AssertionError(f"Unexpected request {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PixabayMediaProvider("secret-pix-key", client=client)
        hits = provider.search_images("mountain sunrise", count=2)
        assert len(hits) == 2
        assert hits[0]["id"] == "9001"
        assert hits[0]["source"] == "pixabay"
        assert hits[0]["attribution"] == "Image by alpinist on Pixabay"

        img_provider = PixabayImageProvider("secret-pix-key", client=client)
        result = img_provider.fetch("mountain sunrise", 0, tmp_path / "pix", 1080, 1920)

    assert result.kind == "image"
    assert result.path.is_file()
    assert result.path.name == "pixabay_img_9001.png"
    assert result.provenance.source == "pixabay"
    assert result.provenance.author == "alpinist"
    assert result.provenance.url == "https://pixabay.com/photos/mountain-9001/"
    assert result.provenance.license == "Pixabay Content License"


def test_g65_pixabay_image_redacts_key_on_error():
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom for secret-pix-key", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(ProviderError) as exc:
            PixabayMediaProvider("secret-pix-key", client=client).search_images("ocean")
    assert "secret-pix-key" not in str(exc.value)


def test_r5_p2_8_pixabay_skips_malformed_dimensions_and_keeps_valid_hits():
    """Round 5 P2 #8: malformed hit dimensions must be skipped per hit rather than discarding valid photos."""

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "hits": [
                    {
                        "id": 1,
                        "imageWidth": "unknown",
                        "imageHeight": 512,
                        "largeImageURL": "https://example.org/1.png",
                    },
                    {"id": 3, "imageWidth": 0, "imageHeight": 512, "largeImageURL": "https://example.org/3.png"},
                    {"id": 4, "imageWidth": True, "imageHeight": 512, "largeImageURL": "https://example.org/4.png"},
                    {"id": 2, "imageWidth": 512, "imageHeight": 512, "largeImageURL": "https://example.org/2.png"},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = PixabayMediaProvider("fixture", client=client)
        hits = provider.search_images("coastal")
    assert [item["id"] for item in hits] == ["2"]
    assert hits[0]["width"] == 512 and hits[0]["height"] == 512


def test_g65_materialize_pixabay_image_through_cost_budget(tmp_path: Path, monkeypatch):
    from video_studio.provider_materialize import materialize_provider_clip
    from video_studio.providers.budget import CostBudget
    from video_studio.render_spec import ProviderRef

    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    png = _png_bytes(64, 64)

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "pixabay.com":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "id": 909,
                            "pageURL": "https://pixabay.com/photos/909/",
                            "user": "cam",
                            "largeImageURL": "https://cdn.pixabay.com/909.png",
                            "imageWidth": 1080,
                            "imageHeight": 1920,
                        }
                    ]
                },
            )
        # The download connects to the checked address and names the real host in the Host header.
        if url == "https://93.184.216.34/909.png" and request.headers["host"] == "cdn.pixabay.com":
            return httpx.Response(200, content=png)
        raise AssertionError(f"Unhandled mock URL: {request.method} {url}")

    real_client_cls = httpx.Client

    class _MockClient(real_client_cls):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(mock_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _MockClient)

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", pixabay_api_key="px-key")
    ref = ProviderRef(kind="image", name="pixabay", prompt="ocean")
    budget = CostBudget(max_usd=1.0, provider="pixabay", model="default")
    mat = materialize_provider_clip(
        ref,
        clip_kind="image",
        dest_dir=tmp_path / "out",
        dest_stem="clip_0",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=settings,
        budget=budget,
        cache_dir=tmp_path / "cache",
    )
    assert mat.path.is_file() and mat.path.stat().st_size > 0
    assert mat.provenance.source == "pixabay"
    assert mat.cost_usd == 0.0


def test_f16_cache_key_resolves_effective_defaults(tmp_path: Path, monkeypatch):
    """Cache hash resolves effective defaults (voice, model, seed) across settings changes."""
    from video_studio.provider_materialize import (
        compute_content_hash,
        materialize_provider_clip,
    )
    from video_studio.providers.budget import CostBudget
    from video_studio.providers.fish_audio_tts import FishAudioTTS
    from video_studio.render_spec import ProviderRef

    synth_calls: list[str | None] = []

    def fake_synth(self, text: str, out: Path) -> Path:
        synth_calls.append(self.voice)
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(struct.pack("<1200h", *([400] * 1200)))
        return out

    monkeypatch.setattr(FishAudioTTS, "synthesize", fake_synth)
    ref = ProviderRef(kind="tts", name="fish_audio", model="s3-pro-free", prompt="Project words.")
    cache_dir = tmp_path / "cache"

    cfg_a = Settings(_env_file=None, fish_api_key="fixture", fish_audio_voice="fish:ref_alpha")
    cfg_b = Settings(_env_file=None, fish_api_key="fixture", fish_audio_voice="fish:ref_beta")
    cfg_alt = Settings(
        _env_file=None,
        fish_api_key="fixture",
        fish_audio_voice="fish:ref_beta",
        fish_audio_tts_model="s2.1-pro-free",
    )

    m1 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "alpha",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_a,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    m2 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "beta",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_b,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    m3 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "beta2",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_b,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    assert m1.provenance.voice == "ref_alpha" and not m1.cached and m1.cost_usd == 0.0
    assert m2.provenance.voice == "ref_beta" and not m2.cached and m2.cost_usd == 0.0
    assert m3.provenance.voice == "ref_beta" and m3.cached
    assert synth_calls == ["ref_alpha", "ref_beta"]

    ref_default_model = ProviderRef(kind="tts", name="fish_audio", prompt="Project words.")
    h_b = compute_content_hash(
        ref_default_model,
        tenant_id=None,
        clip_kind="audio",
        provider_kind="tts",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=Settings(_env_file=None, fish_audio_voice="ref_beta", fish_audio_tts_model="s3-pro-free"),
    )
    h_alt = compute_content_hash(
        ref_default_model,
        tenant_id=None,
        clip_kind="audio",
        provider_kind="tts",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_alt,
    )
    assert h_b != h_alt

    img_ref = ProviderRef(kind="image", name="pixabay", prompt="ocean")
    h_seed1 = compute_content_hash(
        img_ref,
        tenant_id=None,
        clip_kind="image",
        provider_kind="image",
        width=1080,
        height=1920,
        duration_ms=1000,
        seed=1,
        settings=cfg_a,
    )
    h_seed2 = compute_content_hash(
        img_ref,
        tenant_id=None,
        clip_kind="image",
        provider_kind="image",
        width=1080,
        height=1920,
        duration_ms=1000,
        seed=2,
        settings=cfg_a,
    )
    assert h_seed1 != h_seed2
