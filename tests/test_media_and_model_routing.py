"""Offline tests for G65 (Pixabay still images) and G67 (OpenAI direct imagegen)."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio.config import Settings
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


def test_g67_dalle_size_mapping_and_b64_generation(tmp_path: Path, monkeypatch):
    from video_studio.providers import openai_images

    # Default model (gpt-image-1) uses 1536x1024 / 1024x1536 / 1024x1024.
    assert resolve_dalle_size("1920x1080") == "1536x1024"
    assert resolve_dalle_size("1080x1920") == "1024x1536"
    assert resolve_dalle_size("1080x1080") == "1024x1024"
    # Legacy dall-e-3 still maps to its own dimensions when explicitly requested.
    assert resolve_dalle_size("1920x1080", model="dall-e-3") == "1792x1024"
    assert resolve_dalle_size("1080x1920", model="dall-e-3") == "1024x1792"

    # Without an approved model, retired gpt-image-1 must refuse before any HTTP call.
    with httpx.Client(transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError(req)))) as client:
        retired = OpenAIImageProvider("oa-key", model="gpt-image-1", quality="hd", client=client)
        assert retired.verify_model_available() is False
        assert retired.estimate_cost("1920x1080").estimated_usd is None
        with pytest.raises(ProviderError, match="retired"):
            retired.generate("Cinematic sunrise thumbnail", size="1280x720", output_path=tmp_path / "retired.png")

    # When an approved model is configured, GET /v1/models precedes POST /v1/images/generations.
    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1"}))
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


def test_f5_openai_unavailable_model_sends_zero_generation_requests(tmp_path: Path, monkeypatch):
    from video_studio.providers import openai_images

    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1"}))
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.startswith("/v1/models/"):
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        raise AssertionError(f"generation endpoint must not be called when model unavailable: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gen = OpenAIImageProvider("oa-key", model="gpt-image-1", client=client)
        with pytest.raises(ProviderError, match="not available"):
            gen.fetch("Sunset", 0, tmp_path / "imgs", 1080, 1920)
    assert seen == [("GET", "/v1/models/gpt-image-1")]


def test_g67_dalle_url_download_and_pipeline_wiring(tmp_path: Path, monkeypatch):
    from video_studio.providers import openai_images

    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1"}))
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


def test_f4_unified_visual_selection_and_pricing_with_and_without_openai_key(monkeypatch):
    from video_studio.director.media import OpenAIImages
    from video_studio.estimate import _estimate_media
    from video_studio.pipeline import build_director, resolve_visuals, visuals_catalog
    from video_studio.providers import openai_images
    from video_studio.providers.offline import ProceduralMediaProvider

    with_key = Settings(
        _env_file=None,
        media_provider="dalle",
        openai_api_key="oa-key",
        openrouter_api_key="or-key",
    )
    without_key = Settings(_env_file=None, media_provider="dalle", openai_api_key="", openrouter_api_key="or-key")

    # 0. Finding #4: By default all legacy OpenAI image models (gpt-image-1, gpt-image-1-mini, dall-e-3) are retired.
    # Catalog, job resolution, estimate, and Director MUST all treat it as unavailable and never switch to OpenRouter.
    cat_retired = visuals_catalog(with_key)
    assert cat_retired["default"] == "stock"
    assert cat_retired["options"][0]["available"] is False
    assert "retired" in cat_retired["options"][0]["cost_note"].lower()
    assert resolve_visuals(with_key, None).used == "stock"
    ai_retired = resolve_visuals(with_key, "ai")
    assert ai_retired.used == "stock" and ai_retired.warning
    assert isinstance(build_providers(with_key, visuals=None).media, ProceduralMediaProvider)
    assert _estimate_media("topic", "ai", scenes=3, settings=with_key).estimated_usd is None
    with pytest.raises(ProviderError, match="retired"):
        build_director(with_key, None, visuals="ai")
    dir_stock = build_director(with_key, None, visuals="stock")
    assert dir_stock.images is None and dir_stock.images_fallback is None

    # 1. When an approved supported model exists and OpenAI key is set, every path agrees.
    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1"}))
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
        assert deps.images_fallback is None

    resolved_stock = resolve_visuals(with_key, "stock")
    assert resolved_stock.used == "stock"
    assert isinstance(build_providers(with_key, visuals="stock").media, ProceduralMediaProvider)
    est_stock = _estimate_media("topic", resolved_stock.used, scenes=3, settings=with_key)
    assert est_stock.provider == "stock" and est_stock.estimated_usd == 0.0 and est_stock.max_usd == 0.0

    # 2. Without OpenAI key: unavailable everywhere; explicit ai and default fall back to stock cleanly.
    cat_off = visuals_catalog(without_key)
    assert cat_off["options"][0]["available"] is False
    assert cat_off["default"] == "stock"
    assert isinstance(build_providers(without_key, visuals="stock").media, ProceduralMediaProvider)
    ai_no_key = resolve_visuals(without_key, "ai")
    assert ai_no_key.used == "stock" and ai_no_key.warning
    assert isinstance(build_providers(without_key, visuals="ai").media, ProceduralMediaProvider)
    assert resolve_visuals(without_key, None).used == "stock"
    est_no_key = _estimate_media("topic", "ai", scenes=3, settings=without_key)
    assert est_no_key.provider == "dalle" and est_no_key.estimated_usd is None


def test_f3_and_f22_materialize_all_six_builtin_adapters_and_dynamic_pricing(tmp_path: Path, monkeypatch):
    import struct
    import wave

    from video_studio.provider_materialize import (
        estimate_provider_cost_usd,
        materialize_provider_clip,
    )
    from video_studio.providers import openai_images
    from video_studio.providers.budget import CostBudget
    from video_studio.render_spec import ProviderRef

    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1", "gpt-image-1-mini"}))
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


def test_f16_and_f18_cache_key_resolves_defaults_and_public_estimator_matches_materialize(tmp_path: Path, monkeypatch):
    """Findings #16 & #18: cache hash resolves effective defaults (voice, model, quality, seed),
    and public RenderSpec estimator shares the exact same pricing logic as materialize without fake receipts."""
    import struct
    import wave
    from types import SimpleNamespace

    from video_studio.provider_materialize import (
        compute_content_hash,
        estimate_provider_cost_usd,
        materialize_provider_clip,
    )
    from video_studio.providers.budget import CostBudget
    from video_studio.providers.openai_tts import OpenAITTS
    from video_studio.render_spec import ProviderRef, _clip_provider_cost

    # 1. Finding #16: Changing default settings.openai_tts_voice from nova -> echo must invalidate cache.
    synth_calls: list[str] = []

    def fake_synth(self, text: str, out: Path) -> Path:
        synth_calls.append(self.voice)
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(struct.pack("<1200h", *([400] * 1200)))
        return out

    monkeypatch.setattr(OpenAITTS, "synthesize", fake_synth)
    ref = ProviderRef(kind="tts", name="openai", prompt="Project words.")
    cache_dir = tmp_path / "cache"

    cfg_nova = Settings(_env_file=None, openai_api_key="fixture", openai_tts_voice="nova")
    cfg_echo = Settings(_env_file=None, openai_api_key="fixture", openai_tts_voice="echo")
    cfg_hd = Settings(_env_file=None, openai_api_key="fixture", openai_tts_voice="echo", openai_tts_model="tts-1")

    m1 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "nova",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_nova,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    m2 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "echo",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_echo,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    # Repeat echo unchanged -> cache hit (no 3rd synthesis!).
    m3 = materialize_provider_clip(
        ref,
        clip_kind="audio",
        dest_dir=tmp_path / "echo2",
        dest_stem="narration",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_echo,
        budget=CostBudget(max_usd=1.0),
        cache_dir=cache_dir,
    )
    assert m1.provenance.voice == "nova" and not m1.cached
    assert m2.provenance.voice == "echo" and not m2.cached
    assert m3.provenance.voice == "echo" and m3.cached
    assert synth_calls == ["nova", "echo"]

    # Changing default TTS model or image quality or selection seed changes the content hash.
    h_echo = compute_content_hash(
        ref,
        tenant_id=None,
        clip_kind="audio",
        provider_kind="tts",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_echo,
    )
    h_model = compute_content_hash(
        ref,
        tenant_id=None,
        clip_kind="audio",
        provider_kind="tts",
        width=1080,
        height=1920,
        duration_ms=1000,
        settings=cfg_hd,
    )
    assert h_echo != h_model

    img_ref = ProviderRef(kind="image", name="dalle", prompt="ocean")
    h_med = compute_content_hash(
        img_ref,
        tenant_id=None,
        clip_kind="image",
        provider_kind="image",
        width=1080,
        height=1920,
        duration_ms=1000,
        seed=1,
        settings=Settings(_env_file=None, openai_image_quality="medium"),
    )
    h_high = compute_content_hash(
        img_ref,
        tenant_id=None,
        clip_kind="image",
        provider_kind="image",
        width=1080,
        height=1920,
        duration_ms=1000,
        seed=1,
        settings=Settings(_env_file=None, openai_image_quality="high"),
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
        settings=Settings(_env_file=None, openai_image_quality="medium"),
    )
    assert len({h_med, h_high, h_seed2}) == 3

    # 2. Finding #18: Public RenderSpec estimator matches materialize_provider_clip estimator identically.
    for pkind, name, clip_kind in [
        ("tts", "openai", "audio"),
        ("tts", "fal", "audio"),
        ("tts", "replicate", "audio"),
        ("tts", "elevenlabs", "audio"),
        ("tts", "fish_audio", "audio"),
        ("image", "dalle", "image"),
        ("image", "pixabay", "image"),
    ]:
        pref = ProviderRef(kind=pkind, name=name, prompt="ambient")
        clip_ns = SimpleNamespace(provider=pref, kind=clip_kind)
        pub = _clip_provider_cost("/probe", clip_ns, cfg_nova)
        mat_est = estimate_provider_cost_usd(pkind, pref, cfg_nova)
        assert pub.cost_usd == (round(mat_est, 6) if mat_est is not None else None)
