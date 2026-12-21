"""Dedicated Images API tests use an in-process transport, generated PNGs and a temporary job ledger."""

import base64
import io
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.pipeline import build_providers, resolve_visuals, visuals_catalog
from video_studio.providers.base import ProviderError
from video_studio.providers.openrouter_images import DEFAULT_MODEL, JOURNAL, OpenRouterImageProvider


def png(size=(32, 18), color="blue"):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


def setup_provider(tmp_path, *, cap="0.018", cost=0.009, price=0.009, intercept=None):
    seen = []

    def handle(request):
        if request.method == "GET":
            assert request.url.path == f"/api/v1/images/models/{DEFAULT_MODEL}/endpoints"
            tier = {"billable": "output_image", "unit": "image", "cost_usd": price, "variant": "1k"}
            return httpx.Response(200, json={"id": DEFAULT_MODEL, "endpoints": [{"pricing": [tier]}]})
        assert request.method == "POST" and request.url.path == "/api/v1/images"
        assert request.headers["authorization"] == "Bearer offline-test-key"
        body = json.loads(request.content)
        seen.append(body)
        rows = json.loads((tmp_path / JOURNAL).read_text())["shots"]
        assert any(row["status"] == "pending" for row in rows.values())
        if intercept:
            return intercept(request)
        a, b = (int(s) for s in body["aspect_ratio"].split(":"))
        scale = 1024 // max(a, b)
        ratio = (a * scale, b * scale)
        return httpx.Response(
            200,
            json={
                "id": f"gen-{len(seen)}",
                "usage": {"cost": cost, "total_tokens": 17},
                "data": [{"b64_json": base64.b64encode(png(ratio)).decode()}],
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return OpenRouterImageProvider("offline-test-key", max_job_usd=cap, client=http), seen


@pytest.mark.parametrize(("canvas", "ratio"), [((1920, 1080), "16:9"), ((1080, 1920), "9:16"), ((800, 800), "1:1")])
def test_draw_and_resume(tmp_path, canvas, ratio):
    source, seen = setup_provider(tmp_path, cost=0.0087)
    ref = tmp_path / "character.png"
    ref.write_bytes(png())
    args = dict(shot_id="kitchen-3", work_dir=tmp_path, canvas=canvas, references=[ref], seed=71)
    result = source.draw("An empty kitchen at dusk", **args)
    assert result.path.is_file() and not result.cached and result.generation_id == "gen-1"
    assert result.cost_usd == Decimal("0.0087") and result.usage["total_tokens"] == 17
    assert source.recorded_cost(tmp_path) == result.cost_usd
    assert seen == [
        {
            "model": DEFAULT_MODEL,
            "prompt": "An empty kitchen at dusk",
            "n": 1,
            "aspect_ratio": ratio,
            "resolution": "1K",
            "response_format": "b64_json",
            "output_format": "png",
            "seed": 71,
            "input_references": [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + base64.b64encode(ref.read_bytes()).decode()},
                }
            ],
        }
    ]
    fresh, calls = setup_provider(tmp_path)
    assert fresh.draw("An empty kitchen at dusk", **args).cached and not calls
    ref.write_bytes(png(color="red"))
    with pytest.raises(ProviderError, match="request changed"):
        fresh.draw("An empty kitchen at dusk", **args)
    assert not calls


@pytest.mark.parametrize(
    "fault", ["timeout", "missing_cost", "corrupt_response", "no_image", "invalid_image", "http_503"]
)
def test_ambiguous_dispatch_or_charged_failure_survives_restart(tmp_path, fault):
    def broken(request):
        if fault == "timeout":
            raise httpx.ReadTimeout("interrupted", request=request)
        if fault == "http_503":
            return httpx.Response(503)
        if fault == "corrupt_response":
            return httpx.Response(200, content=b"partial{")
        return httpx.Response(
            200,
            json={
                "id": "gen-known",
                "usage": {} if fault == "missing_cost" else {"cost": 0.009},
                "data": [] if fault == "no_image" else [{"b64_json": "broken"}],
            },
        )

    provider, _ = setup_provider(tmp_path, intercept=broken)
    with pytest.raises(ProviderError):
        provider.draw("sky", work_dir=tmp_path, shot_id="s1")
    restarted, posts = setup_provider(tmp_path)
    with pytest.raises(ProviderError, match="prior (failed|uncertain) dispatch"):
        restarted.draw("sky", work_dir=tmp_path, shot_id="s1")
    if fault in ("no_image", "invalid_image"):
        assert restarted.recorded_cost(tmp_path) == Decimal("0.009")
    else:
        with pytest.raises(ProviderError, match="unknown"):
            restarted.draw("garden", work_dir=tmp_path, shot_id="s2")
    assert not posts


def test_price_and_concurrent_job_cap(tmp_path):
    expensive, paid = setup_provider(tmp_path, price=0.010)
    with pytest.raises(ProviderError, match="price"):
        expensive.draw("sky", work_dir=tmp_path, shot_id="sky")
    assert not paid
    provider, posts = setup_provider(tmp_path, cap=0.009)

    def draw(i):
        try:
            return provider.draw("sky", work_dir=tmp_path, shot_id=f"s{i}")
        except ProviderError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(draw, range(4)))
    assert len(posts) == 1 and sum(r == "OpenRouter image job budget exhausted" for r in results) == 3
    assert provider.recorded_cost(tmp_path) == Decimal("0.009")


def test_bad_cache_and_pending_after_crash(tmp_path):
    provider, seen = setup_provider(tmp_path)
    result = provider.draw("sky", shot_id="s1", work_dir=tmp_path)
    result.path.write_bytes(b"changed")
    with pytest.raises(ProviderError, match="restore the recorded image"):
        provider.draw("sky", shot_id="s1", work_dir=tmp_path)

    def crash(request):
        raise KeyboardInterrupt

    interrupted, _ = setup_provider(tmp_path, intercept=crash)
    with pytest.raises(KeyboardInterrupt):
        interrupted.draw("sea", shot_id="s2", work_dir=tmp_path)
    with pytest.raises(ProviderError, match="prior pending dispatch"):
        provider.draw("sea", shot_id="s2", work_dir=tmp_path)
    assert len(seen) == 1
    with pytest.raises(ProviderError, match="reconciliation"):
        interrupted.recorded_cost(tmp_path)


def test_normal_studio_and_director_select_explicit_source_or_requested_stock(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        media_provider="openrouter_image",
        openrouter_api_key="key",
        pipeline="director",
        pexels_api_key="pexels",
        replicate_api_token="replicate",
        fal_api_key="fal",
    )
    providers = build_providers(settings)
    assert providers.media.name == "openrouter_image"
    assert providers.director.generated_images_only and providers.director.images.name == "openrouter_image"
    assert providers.director.images_backup is providers.director.images_fallback is providers.director.stock is None
    assert providers.director.fallback_media is None and visuals_catalog(settings)["default"] == "ai"
    stock = build_providers(settings, visuals="stock")
    assert (
        stock.director.images is None and stock.director.stock is not None and not stock.director.generated_images_only
    )
    missing_key = settings.model_copy(update={"openrouter_api_key": "", "pipeline": "legacy"})
    assert resolve_visuals(missing_key, "ai").used == "ai"
    with pytest.raises(ProviderError, match="VS_OPENROUTER_API_KEY"):
        build_providers(missing_key, visuals="ai")


def test_one_shot_render_resume_and_derived_edit_keep_their_own_charges(tmp_path):
    import shutil

    from tests.director_fixtures import ToneTTS
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.script_text import CustomScriptProvider
    from video_studio.templates import get_template

    job = tmp_path / "original"
    provider, posts = setup_provider(job / "media")
    script = CustomScriptProvider("The morning bell rings.\n\nA blue bird takes flight.")
    providers = Providers(script, provider, ToneTTS(1.1))
    settings = Settings(_env_file=None, research="off", resolve_enabled=False)
    template = get_template("minimal").model_copy(update={"canvas": (270, 480)})
    summary = run_pipeline("Morning bell", job, providers, settings, template=template)
    assert summary["media_cost_usd"] == 0.018 and summary["scenes"] == 2 and summary["captions"] == 2
    assert (summary["width"], summary["height"]) == template.canvas and (job / "output.mp4").stat().st_size > 1000
    assert len(posts) == 2 and all(p["aspect_ratio"] == "9:16" for p in posts)

    # The service uses fresh provider objects on retries. A derived edit copies its parent's media directory.
    fresh, retried = setup_provider(job / "media")
    resumed = run_pipeline("Morning bell", job, Providers(script, fresh, ToneTTS(1.1)), settings, template=template)
    assert resumed["media_cost_usd"] == 0.018 and not retried
    derivative = tmp_path / "edit"
    shutil.copytree(job, derivative)
    edited = run_pipeline(
        "Morning bell", derivative, Providers(script, fresh, ToneTTS(1.1)), settings, template=template
    )
    assert edited["media_cost_usd"] == 0 and not retried


def test_director_sources_keep_style_and_reuse_receipt_without_double_charge(tmp_path):
    from tests.test_director_gates import ctx
    from video_studio.director.media import candidates_for
    from video_studio.director.models import Shot, StyleBible

    context = ctx(tmp_path)
    context.template = context.template.model_copy(update={"canvas": (1920, 1080)})
    work = tmp_path / "director" / "candidates"
    source, seen = setup_provider(work)
    context.deps.generated_images_only = True
    context.deps.images = source
    shot = Shot(
        id="s1",
        line=0,
        beat="b1",
        intent="A single brass bell hangs in a kitchen",
        source="stock_photo",
        query="brass bell",
        subject="bell",
        weight=1,
        camera="static",
        on_screen="",
    )
    style = StyleBible(look="ink on paper", palette="indigo and gold", lighting="window", lens="35mm")
    args = (context, shot, style, "bell", "Bell above a stove", 1, set(), [])
    first = candidates_for(*args)
    assert first[0].source == "openrouter_image" and (tmp_path / first[0].thumb).is_file()
    assert "ink on paper" in seen[0]["prompt"] and "16:9" in seen[0]["prompt"]
    assert "Bell above a stove" in seen[0]["prompt"] and "9:16" not in seen[0]["prompt"]
    assert candidates_for(*args) == first and len(seen) == 1 and context.director.spent == 0.009
    context.deps.images = None
    with pytest.raises(ProviderError, match="unavailable"):
        candidates_for(*args)
    assert not context.deps.stock.queries


def test_replacing_images_or_the_source_cannot_reuse_stock_checkpoint(tmp_path):
    from tests.test_director_gates import ctx
    from video_studio.director.runner import CheckpointError, State, _require_same_request

    context = ctx(tmp_path)
    state = State(tmp_path)
    _require_same_request(state, context)
    state.path.parent.mkdir(parents=True)
    state.save([])
    context.deps.generated_images_only = True
    with pytest.raises(CheckpointError, match="image provider"):
        _require_same_request(state, context)


def test_director_cap_accounts_for_other_agents_and_charged_invalid_images(tmp_path):
    from tests.test_director_gates import ctx
    from video_studio.director.media import candidates_for
    from video_studio.director.models import Shot, StyleBible

    context = ctx(tmp_path)
    work = tmp_path / "director" / "candidates"

    def invalid(request):
        return httpx.Response(200, json={"generation_id": "gen-paid-failure", "usage": {"cost": 0.009}, "data": []})

    provider, calls = setup_provider(work, intercept=invalid)
    context.deps.generated_images_only, context.deps.images = True, provider
    context.director.charge("story", "writer", context.director.config.max_usd - 0.009)
    shot = Shot(
        id="s1",
        line=0,
        beat="b1",
        intent="Gold bell near the stove",
        source="ai_image",
        query="bell",
        prompt="Gold bell near the iron stove",
        subject="bell",
        weight=1,
        camera="static",
        on_screen="",
    )
    style = StyleBible(look="etching", palette="gold", lighting="sun", lens="35mm")
    with pytest.raises(ProviderError, match="dispatch failed"):
        candidates_for(context, shot, style, "bell", "", 1, set(), [])
    assert len(calls) == 1 and context.director.spent == context.director.config.max_usd
    with pytest.raises(ProviderError, match="budget"):
        candidates_for(context, shot, style, "bell", "", 2, set(), [])
    assert len(calls) == 1
