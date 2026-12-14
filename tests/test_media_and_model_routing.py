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
    # Default model (gpt-image-1) uses 1536x1024 / 1024x1536 / 1024x1024.
    assert resolve_dalle_size("1920x1080") == "1536x1024"
    assert resolve_dalle_size("1080x1920") == "1024x1536"
    assert resolve_dalle_size("1080x1080") == "1024x1024"
    # Legacy dall-e-3 still maps to its own dimensions when explicitly requested.
    assert resolve_dalle_size("1920x1080", model="dall-e-3") == "1792x1024"
    assert resolve_dalle_size("1080x1920", model="dall-e-3") == "1024x1792"

    png = _png_bytes(64, 64)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET" and request.url.path == "/v1/models/gpt-image-1":
            return httpx.Response(200, json={"id": "gpt-image-1"})
        if request.method == "POST" and request.url.path == "/v1/images/generations":
            body = json.loads(request.content)
            assert body["model"] == "gpt-image-1"
            assert body["size"] == "1536x1024"
            assert body["quality"] == "high"
            assert "style" not in body
            assert "response_format" not in body
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode("ascii")}]})
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gen = OpenAIImageProvider("oa-key", model="gpt-image-1", quality="hd", client=client)
        assert gen.estimate_cost("1920x1080").estimated_usd == pytest.approx(0.25)
        assert gen.estimate_cost("1024x1024", quality="low").estimated_usd == pytest.approx(0.011)
        res = gen.generate(
            "Cinematic sunrise thumbnail",
            size="1280x720",
            output_path=tmp_path / "thumb.png",
        )

    assert res.kind == "image"
    assert res.path == tmp_path / "thumb.png"
    assert res.path.read_bytes() == png
    assert res.provenance.source == "openai"
    assert len(seen) == 2


def test_f5_openai_unavailable_model_sends_zero_generation_requests(tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.startswith("/v1/models/"):
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        raise AssertionError(f"generation endpoint must not be called when model unavailable: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gen = OpenAIImageProvider("oa-key", model="dall-e-3", client=client)
        with pytest.raises(ProviderError, match="not available"):
            gen.fetch("Sunset", 0, tmp_path / "imgs", 1080, 1920)
    assert seen == [("GET", "/v1/models/dall-e-3")]


def test_g67_dalle_url_download_and_pipeline_wiring(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    png = _png_bytes(48, 48)
    img_url = "https://oaidalleapiprodscus.blob.core.windows.net/img.png"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/models/gpt-image-1":
            return httpx.Response(200, json={"id": "gpt-image-1"})
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["size"] == "1024x1536"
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


def test_f4_unified_visual_selection_and_pricing_with_and_without_openai_key():
    from video_studio.director.media import OpenAIImages
    from video_studio.estimate import _estimate_media
    from video_studio.pipeline import build_director, resolve_visuals, visuals_catalog
    from video_studio.providers.offline import ProceduralMediaProvider

    with_key = Settings(
        _env_file=None,
        media_provider="dalle",
        openai_api_key="oa-key",
        openrouter_api_key="or-key",
    )
    without_key = Settings(_env_file=None, media_provider="dalle", openai_api_key="", openrouter_api_key="or-key")

    # 1. With OpenAI key: default, explicit ai, and explicit stock agree across catalog, estimate, jobs, director.
    cat_on = visuals_catalog(with_key)
    assert cat_on["default"] == "ai"
    assert cat_on["options"][0]["available"] is True

    for choice in (None, "ai"):
        resolved = resolve_visuals(with_key, choice)
        assert resolved.used == "ai"
        provs = build_providers(with_key, visuals=choice)
        assert isinstance(provs.media, OpenAIImageProvider)
        est = _estimate_media("topic", resolved.used, scenes=3, settings=with_key)
        assert est.provider == "dalle"
        assert est.estimated_usd is not None and est.estimated_usd > 0
        deps = build_director(with_key, None, visuals=resolved.used)
        assert isinstance(deps.images, OpenAIImages)

    resolved_stock = resolve_visuals(with_key, "stock")
    assert resolved_stock.used == "stock"
    assert isinstance(build_providers(with_key, visuals="stock").media, ProceduralMediaProvider)
    est_stock = _estimate_media("topic", resolved_stock.used, scenes=3, settings=with_key)
    assert est_stock.provider == "stock" and est_stock.estimated_usd == 0.0 and est_stock.max_usd == 0.0

    # 2. Without OpenAI key: explicit stock succeeds without key; explicit ai falls back to stock;
    # default fails on build.
    cat_off = visuals_catalog(without_key)
    assert cat_off["options"][0]["available"] is False

    assert isinstance(build_providers(without_key, visuals="stock").media, ProceduralMediaProvider)
    ai_no_key = resolve_visuals(without_key, "ai")
    assert ai_no_key.used == "stock" and ai_no_key.warning
    assert isinstance(build_providers(without_key, visuals="ai").media, ProceduralMediaProvider)

    default_no_key = resolve_visuals(without_key, None)
    assert default_no_key.used == "ai"
    est_no_key = _estimate_media("topic", default_no_key.used, scenes=3, settings=without_key)
    assert est_no_key.provider == "dalle" and est_no_key.estimated_usd is None
    with pytest.raises(ProviderError, match="VS_OPENAI_API_KEY"):
        build_providers(without_key, visuals=None)


def test_f3_and_f22_materialize_all_six_builtin_adapters_and_dynamic_pricing(tmp_path: Path, monkeypatch):
    import struct
    import wave

    from video_studio.provider_materialize import (
        estimate_provider_cost_usd,
        materialize_provider_clip,
    )
    from video_studio.providers.budget import CostBudget
    from video_studio.render_spec import ProviderRef

    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])

    png = _png_bytes(64, 64)
    # Build tiny valid PCM WAV bytes.
    wav_path = tmp_path / "sample.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(struct.pack("<2400h", *([500] * 2400)))
    wav_bytes = wav_path.read_bytes()
    pcm_bytes = struct.pack("<2400h", *([500] * 2400))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and request.url.path.startswith("/v1/models/"):
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[-1]})
        if request.url.path == "/v1/images/generations":
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode("ascii")}]})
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
        if url == "https://cdn.pixabay.com/909.png":
            return httpx.Response(200, content=png)
        if request.url.path == "/v1/audio/speech":
            return httpx.Response(200, content=wav_bytes)
        if request.url.host == "api.elevenlabs.io":
            return httpx.Response(200, content=pcm_bytes)
        if request.url.host == "queue.fal.run":
            if request.method == "POST":
                return httpx.Response(
                    200,
                    json={
                        "request_id": "fal_req_1",
                        "status_url": "https://queue.fal.run/fal-ai/kokoro/requests/fal_req_1/status",
                        "response_url": "https://queue.fal.run/fal-ai/kokoro/requests/fal_req_1",
                    },
                )
            if request.url.path.endswith("/status"):
                return httpx.Response(200, json={"status": "COMPLETED"})
            return httpx.Response(200, json={"audio": {"url": "https://cdn.fal.media/out.wav"}})
        if url == "https://cdn.fal.media/out.wav":
            return httpx.Response(200, content=wav_bytes)
        if request.url.host == "api.replicate.com":
            return httpx.Response(
                200,
                json={"id": "pred_1", "status": "succeeded", "output": "https://replicate.delivery/out.wav"},
            )
        if url == "https://replicate.delivery/out.wav":
            return httpx.Response(200, content=wav_bytes)
        raise AssertionError(f"Unhandled mock URL: {request.method} {url}")

    real_client_cls = httpx.Client

    class _MockClient(real_client_cls):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(mock_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _MockClient)

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        openai_api_key="oa-key",
        pixabay_api_key="px-key",
        elevenlabs_api_key="el-key",
        elevenlabs_voice_id="el_voice_1",
        fal_api_key="fal-key",
        replicate_api_token="rep-key",
    )

    # Finding #22: estimates vary by length, image size, and model, and unknown returns None.
    short_tts = estimate_provider_cost_usd("tts", ProviderRef(kind="tts", name="openai", prompt="Hi"), settings)
    long_tts = estimate_provider_cost_usd(
        "tts", ProviderRef(kind="tts", name="openai", prompt="Hello " * 120), settings
    )
    assert short_tts is not None and long_tts is not None and long_tts > short_tts

    sq_img = estimate_provider_cost_usd(
        "image", ProviderRef(kind="image", name="dalle", prompt="x"), settings, width=1024, height=1024
    )
    port_img = estimate_provider_cost_usd(
        "image", ProviderRef(kind="image", name="dalle", prompt="x"), settings, width=1080, height=1920
    )
    mini_img = estimate_provider_cost_usd(
        "image",
        ProviderRef(kind="image", name="dalle", model="gpt-image-1-mini", prompt="x"),
        settings,
        width=1024,
        height=1024,
    )
    assert sq_img is not None and port_img is not None and mini_img is not None
    assert port_img > sq_img > mini_img
    assert (
        estimate_provider_cost_usd(
            "tts", ProviderRef(kind="tts", name="openai", model="unknown-model", prompt="Hi"), settings
        )
        is None
    )

    # Finding #3: materialize all 6 previously unimplemented builtin adapters through CostBudget.
    cases = [
        ("image", ProviderRef(kind="image", name="dalle", prompt="sunrise"), True),
        ("image", ProviderRef(kind="image", name="pixabay", prompt="ocean"), False),
        ("audio", ProviderRef(kind="tts", name="openai", prompt="Hello OpenAI narration"), True),
        ("audio", ProviderRef(kind="tts", name="elevenlabs", prompt="Hello ElevenLabs narration"), True),
        ("audio", ProviderRef(kind="tts", name="fal", prompt="Hello fal narration"), True),
        ("audio", ProviderRef(kind="tts", name="replicate", prompt="Hello replicate narration"), True),
    ]
    for idx, (clip_kind, ref, paid) in enumerate(cases):
        budget = CostBudget(max_usd=1.0, provider=ref.name, model=ref.model or "default")
        mat = materialize_provider_clip(
            ref,
            clip_kind=clip_kind,
            dest_dir=tmp_path / f"out_{idx}",
            dest_stem=f"clip_{idx}",
            width=1080,
            height=1920,
            duration_ms=1000,
            settings=settings,
            budget=budget,
            cache_dir=tmp_path / "cache",
        )
        assert mat.path.is_file() and mat.path.stat().st_size > 0
        assert mat.provenance.source in {"openai", "pixabay", "elevenlabs", "fal", "replicate"}
        if paid:
            assert mat.cost_usd > 0
            assert budget.spent_usd > 0
        else:
            assert mat.cost_usd == 0.0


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
    # Winning local clips cost $0.00; failed uncertain fal 503 attempts are accounted fail-closed in actual_cost_usd.
    assert result["settled_cost_usd"] == 0.0
    assert result["budget_uncertain_usd"] > 0.0
    assert result["actual_cost_usd"] == pytest.approx(result["budget_uncertain_usd"])
    assert "kling-2.1" in called
    assert "local" in called
    assert "wan-2.2" in MODEL_REGISTRY
