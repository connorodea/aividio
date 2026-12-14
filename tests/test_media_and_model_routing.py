"""Offline tests for G65 (Pixabay still images), G67 (DALL-E direct imagegen), and G68 (model router)."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.director.model_router import (
    MODEL_REGISTRY,
    SectionModelRouter,
    resolve_category,
)
from video_studio.pipeline import build_providers
from video_studio.providers.base import ProviderError
from video_studio.providers.openai_images import OpenAIImageProvider, resolve_dalle_size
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


# ---------------------------------------------------------------------------
# G67: Direct DALL-E image generation for pictures and thumbnails
# ---------------------------------------------------------------------------


def test_g67_dalle_size_mapping_and_b64_generation(tmp_path: Path):
    assert resolve_dalle_size("1920x1080") == "1792x1024"
    assert resolve_dalle_size("1080x1920") == "1024x1792"
    assert resolve_dalle_size("1080x1080") == "1024x1024"

    png = _png_bytes(64, 64)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET" and request.url.path == "/v1/models/dall-e-3":
            return httpx.Response(200, json={"id": "dall-e-3"})
        if request.method == "POST" and request.url.path == "/v1/images/generations":
            body = json.loads(request.content)
            assert body["model"] == "dall-e-3"
            assert body["size"] == "1792x1024"
            assert body["quality"] == "hd"
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode("ascii")}]})
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gen = OpenAIImageProvider("oa-key", model="dall-e-3", quality="hd", client=client)
        assert gen.estimate_cost("1920x1080").estimated_usd == pytest.approx(0.08)
        res = gen.generate(
            "Cinematic sunrise thumbnail",
            size="1280x720",
            output_path=tmp_path / "thumb.png",
            verify_model=True,
        )

    assert res.kind == "image"
    assert res.path == tmp_path / "thumb.png"
    assert res.path.read_bytes() == png
    assert res.provenance.source == "openai"
    assert len(seen) == 2


def test_g67_dalle_url_download_and_pipeline_wiring(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    png = _png_bytes(48, 48)
    img_url = "https://oaidalleapiprodscus.blob.core.windows.net/img.png"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": img_url}]})
        if str(request.url) == img_url:
            return httpx.Response(200, content=png)
        raise AssertionError(f"Unexpected {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = OpenAIImageProvider("oa-key", client=client).fetch("Golden hour city", 0, tmp_path / "imgs", 1080, 1920)
    assert res.path.is_file()

    settings = Settings(_env_file=None, media_provider="dalle", openai_api_key="oa-key")
    providers = build_providers(settings)
    assert isinstance(providers.media, OpenAIImageProvider)


# ---------------------------------------------------------------------------
# G68: Multi-model section router + batch cost estimate + local fallback
# ---------------------------------------------------------------------------


def test_g68_resolve_category_and_estimate_batch():
    assert resolve_category({"visual_type": "ai_video"}) == "cinematic"
    assert resolve_category({"visual_type": "quote"}) == "quote_card"
    assert resolve_category({"visual_query": "sunset forest ocean"}) == "nature"
    assert resolve_category({"visual_query": "unboxing product review"}) == "product"
    assert resolve_category({"visual_query": "title intro sequence"}) == "title_card"

    router = SectionModelRouter(preferred_provider="replicate", max_cost_per_video=5.0)
    sections = [
        {"section_number": 0, "visual_type": "title_card", "duration": 4.0},
        {"section_number": 1, "visual_type": "cinematic", "duration": 6.0},
        {"section_number": 2, "visual_query": "peaceful ocean sunset", "duration": 5.0},
    ]
    est = router.estimate_batch(sections)
    assert est["within_budget"] is True
    assert est["sections"][0]["provider"] == "local"
    assert est["sections"][0]["estimated_cost_usd"] == 0.0
    assert est["sections"][1]["provider"] == "replicate"
    assert est["sections"][2]["category"] == "nature"
    assert est["total_usd"] > 0.0
    assert est["model_count"] >= 2


def test_g68_generate_batch_falls_back_to_local_and_enforces_budget(tmp_path: Path):
    router = SectionModelRouter(available_providers=("fal", "local"))
    sections = [
        {"section_number": 1, "visual_type": "cinematic", "visual_query": "dramatic city skyline", "duration": 5.0},
        {"section_number": 2, "visual_type": "text_overlay", "visual_query": "Key stat 94%", "duration": 3.0},
    ]

    with pytest.raises(ValueError, match="exceeds max_cost_usd"):
        router.generate_batch(sections, tmp_path / "clips", executors={}, max_cost_usd=0.01)

    called: list[str] = []

    def fail_fal(spec, _prompt, _dur, _out, _img):
        called.append(spec.alias)
        raise RuntimeError("fal 503")

    def run_local(spec, _prompt, _dur, out_path, _img):
        called.append(spec.alias)
        out_path.write_bytes(b"mp4-stub")
        return out_path

    result = router.generate_batch(
        sections,
        tmp_path / "clips",
        executors={"fal": fail_fal, "local": run_local},
        parallel=False,
    )
    assert len(result["clips"]) == 2
    assert result["clips"][0]["source"] == "local/local"
    assert len(result["clips"][0]["fallbacks"]) >= 1
    assert result["actual_cost_usd"] == 0.0
    assert "kling-2.1" in called
    assert "local" in called
    assert "wan-2.2" in MODEL_REGISTRY
