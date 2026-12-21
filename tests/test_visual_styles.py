"""Unit, API, GraphQL, MCP, tenant-isolation, and real-MP4 ffprobe tests for VS-08-012
(Per-job visual style presets and fal.ai model quality tiers)."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from PIL import Image

from video_studio import jobs, visual_styles
from video_studio.config import Settings, get_settings
from video_studio.estimate import estimate_job_plan
from video_studio.pipeline import build_providers
from video_studio.providers.budget import BudgetCapExceeded, CostBudget
from video_studio.providers.fal import FalClient, FalImageProvider, FalVideoProvider
from video_studio.quotas import PLANS, Usage

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _settings(**kwargs: Any) -> Settings:
    base: dict[str, Any] = {
        "pipeline": "legacy",
        "script_provider": "deterministic",
        "media_provider": "fal",
        "tts_provider": "espeak",
        "replicate_api_token": "",
        "fal_api_key": "fal-test-key",
        "pexels_api_key": "",
        "pixabay_api_key": "",
        "openrouter_api_key": "",
    }
    base.update(kwargs)
    return Settings(_env_file=None, **base)


def _png_bytes(rgb: tuple[int, int, int] = (40, 110, 210), size: tuple[int, int] = (816, 1440)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return buf.getvalue()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _fal_transport(
    requests_log: list[httpx.Request],
    *,
    png_data: bytes | None = None,
    video_data: bytes = b"\x00\x00\x00\x18ftypmp42",
) -> httpx.MockTransport:
    img_bytes = png_data or _png_bytes()
    seq = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        url = str(request.url)
        if url.startswith("https://queue.fal.run/fal-ai/") and request.method == "POST":
            seq["n"] += 1
            rid = f"req-{seq['n']}"
            kind = "video" if ("ltx-video" in url or "kling-video" in url) else "image"
            return httpx.Response(
                200,
                json={
                    "request_id": rid,
                    "status_url": f"https://queue.fal.run/requests/{rid}/{kind}/status",
                    "response_url": f"https://queue.fal.run/requests/{rid}/{kind}",
                },
            )
        if url.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url.startswith("https://queue.fal.run/requests/") and url.endswith("/image"):
            return httpx.Response(
                200, json={"images": [{"url": "https://media.fal.run/out.png", "content_type": "image/png"}]}
            )
        if url.startswith("https://queue.fal.run/requests/") and url.endswith("/video"):
            return httpx.Response(200, json={"video": {"url": "https://media.fal.run/out.mp4"}})
        if url == "https://media.fal.run/out.png":
            return httpx.Response(200, content=img_bytes)
        if url == "https://media.fal.run/out.mp4":
            return httpx.Response(200, content=video_data)
        raise AssertionError(f"unexpected fal request: {request.method} {url}")

    return httpx.MockTransport(handler)


# ------------------------------------------------------------------ 1. Pure unit tests (positive & negative)


@pytest.mark.parametrize("slug", ["anime", "watercolor", "claymation", "cinematic", "photorealistic"])
def test_builtin_styles_map_into_fal_image_and_video_prompts(slug: str) -> None:
    spec = visual_styles.BUILTIN_VISUAL_STYLES[slug]
    img_prompt = visual_styles.build_fal_image_prompt("mountain sunrise", spec)
    vid_prompt = visual_styles.build_fal_video_prompt("mountain sunrise", spec)
    neg_prompt = visual_styles.build_fal_negative_prompt(spec)
    assert "mountain sunrise" in img_prompt
    assert spec.prompt_suffix in img_prompt
    assert "vertical 9:16" in img_prompt
    assert spec.prompt_suffix in vid_prompt
    assert spec.negative_prompt is not None and spec.negative_prompt in neg_prompt


def test_quality_tiers_map_to_configured_fal_models_caps_and_plan_allowlists() -> None:
    s = _settings(
        fal_max_usd_per_job=0.20,
        fal_image_model="fal-ai/flux/schnell",
        fal_high_image_model="fal-ai/flux/dev",
        fal_ultra_image_model="fal-ai/flux-pro/v1.1",
        fal_high_max_usd_per_job=0.15,
        fal_ultra_max_usd_per_job=0.50,  # cannot exceed fal_max_usd_per_job (0.20)
        fal_plan_tiers_free="standard",
        fal_plan_tiers_pro="standard,high",
        fal_plan_tiers_business="standard,high,ultra",
    )
    std = visual_styles.resolve_quality_tier(s, "standard", plan_name="free")
    high = visual_styles.resolve_quality_tier(s, "high", plan_name="free")
    ultra = visual_styles.resolve_quality_tier(s, "ultra", plan_name="business")

    assert std.image_model == "fal-ai/flux/schnell"
    assert std.max_usd_per_job == pytest.approx(0.20)
    assert std.allowed_on_plan is True

    assert high.image_model == "fal-ai/flux/dev"
    assert high.max_usd_per_job == pytest.approx(0.15)
    assert high.allowed_on_plan is False

    assert ultra.image_model == "fal-ai/flux-pro/v1.1"
    assert ultra.max_usd_per_job == pytest.approx(0.20)  # clamped to fal_max_usd_per_job
    assert ultra.allowed_on_plan is True

    with pytest.raises(visual_styles.TierNotAllowedError, match="not enabled for the 'free' plan"):
        visual_styles.check_plan_allows_tier(s, "free", "high")
    visual_styles.check_plan_allows_tier(s, "pro", "high")
    with pytest.raises(visual_styles.TierNotAllowedError, match="not enabled for the 'pro' plan"):
        visual_styles.check_plan_allows_tier(s, "pro", "ultra")
    with pytest.raises(ValueError, match="unknown quality tier"):
        visual_styles.resolve_quality_tier(s, "super-duper")


def test_fal_image_and_video_providers_apply_style_tier_provenance_and_cap(tmp_path: Path) -> None:
    log: list[httpx.Request] = []
    clock = _FakeClock()
    http = httpx.Client(transport=_fal_transport(log))
    client = FalClient("k", client=http, poll_interval_s=0.0, sleep=clock.sleep, clock=clock.clock)
    style = visual_styles.BUILTIN_VISUAL_STYLES["watercolor"]

    budget = CostBudget(max_usd=0.10)
    img_provider = FalImageProvider(
        client,
        budget,
        model="fal-ai/flux/dev",
        price_per_megapixel=0.025,
        style=style,
        quality_tier="high",
    )
    img_res = img_provider.fetch("autumn river bridge", 0, tmp_path, 1080, 1920)
    assert img_res.provenance.source == "fal:fal-ai/flux/dev"
    assert img_res.provenance.provider == "fal"
    assert img_res.provenance.model == "fal-ai/flux/dev"
    assert img_res.provenance.visual_style == "watercolor"
    assert img_res.provenance.quality_tier == "high"
    img_submit = next(r for r in log if r.method == "POST")
    assert str(img_submit.url) == "https://queue.fal.run/fal-ai/flux/dev"
    assert style.prompt_suffix in json.loads(img_submit.content)["prompt"]

    vid_provider = FalVideoProvider(
        client,
        budget,
        fallback=img_provider,
        video_scenes=1,
        model="fal-ai/kling-video/v1.6/standard/text-to-video",
        price_per_video=0.05,
        style=visual_styles.BUILTIN_VISUAL_STYLES["anime"],
        quality_tier="ultra",
    )
    vid_res = vid_provider.fetch("neon samurai rooftop", 0, tmp_path, 1080, 1920)
    assert vid_res.provenance.source == "fal:fal-ai/kling-video/v1.6/standard/text-to-video"
    assert vid_res.provenance.visual_style == "anime"
    assert vid_res.provenance.quality_tier == "ultra"
    vid_submit = [r for r in log if r.method == "POST"][1]
    assert str(vid_submit.url) == "https://queue.fal.run/fal-ai/kling-video/v1.6/standard/text-to-video"
    vid_body = json.loads(vid_submit.content)
    assert visual_styles.BUILTIN_VISUAL_STYLES["anime"].prompt_suffix in vid_body["prompt"]
    assert "photorealistic" in vid_body["negative_prompt"]

    # Budget cap still applies: a 0.05 video call cannot fit inside remaining ~0.0206 USD.
    calls_before = len(log)
    with pytest.raises(BudgetCapExceeded):
        vid_provider.fetch("second expensive clip", 0, tmp_path, 1080, 1920)
    assert len(log) == calls_before  # zero HTTP calls sent when over cap
    http.close()


def test_build_providers_prioritizes_fal_when_style_or_tier_requested(tmp_path: Path) -> None:
    s = _settings(data_dir=tmp_path, media_provider="replicate", replicate_api_token="rep-k", fal_api_key="fal-k")
    default_chain = build_providers(s).media.name
    assert default_chain.startswith("replicate_")
    styled_chain = build_providers(s, visual_style="claymation", quality_tier="high").media.name
    assert styled_chain.startswith("fal_")


def test_estimate_computes_fal_cost_dynamically_from_configured_tier_prices() -> None:
    script = "[forest] Fog drifts over pine trees.\n\n[lake] Water reflects the dawn light."
    usage = Usage(period_start=date(2026, 12, 1), render_seconds_used=0, jobs_running=0)

    # Unconfigured high-tier unit price -> estimated_usd is None with explicit reason, max_usd respects cap.
    s_unpriced = _settings(fal_video_scenes=0, fal_max_usd_per_job=0.40)
    est_unpriced = estimate_job_plan(
        topic="Dawn",
        template="bold",
        script=script,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=s_unpriced,
        plan=PLANS["pro"],
        usage=usage,
        now=NOW,
        anchor_day=1,
        visual_style="cinematic",
        quality_tier="high",
    )
    assert est_unpriced.resolved["visual_style"] == "cinematic"
    assert est_unpriced.resolved["quality_tier"] == "high"
    assert est_unpriced.resolved["fal_image_model"] == "fal-ai/flux/dev"
    assert est_unpriced.cost.breakdown["media"].estimated_usd is None
    assert est_unpriced.cost.breakdown["media"].max_usd == pytest.approx(0.40)

    # Configured tier prices -> doubling configured price doubles the estimate (no fixed prices) and clamps to cap.
    s_p1 = _settings(
        fal_video_scenes=0,
        fal_max_usd_per_job=0.50,
        fal_high_image_price_per_megapixel_usd=0.02,
    )
    s_p2 = s_p1.model_copy(update={"fal_high_image_price_per_megapixel_usd": 0.04})
    e1 = estimate_job_plan(
        topic="Dawn",
        template="bold",
        script=script,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=s_p1,
        plan=PLANS["pro"],
        usage=usage,
        now=NOW,
        anchor_day=1,
        visual_style="cinematic",
        quality_tier="high",
    )
    e2 = estimate_job_plan(
        topic="Dawn",
        template="bold",
        script=script,
        voice=None,
        speed=None,
        visuals="ai",
        source_upload_id=None,
        voiceover_upload_id=None,
        captions=None,
        caption_style=None,
        settings=s_p2,
        plan=PLANS["pro"],
        usage=usage,
        now=NOW,
        anchor_day=1,
        visual_style="cinematic",
        quality_tier="high",
    )
    assert e1.cost.estimated_usd is not None and e2.cost.estimated_usd is not None
    assert e2.cost.estimated_usd == pytest.approx(e1.cost.estimated_usd * 2, rel=1e-4)


# ------------------------------------------------------------------ 2. API + DB + Tenant Isolation + GraphQL + MCP


@pytest.fixture
def _no_enqueue(monkeypatch):
    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: queued.append(job_id))
    return queued


@pytest.mark.db
def test_api_visual_styles_crud_and_tenant_isolation(client, make_tenant, _no_enqueue) -> None:
    _, auth_a = make_tenant("vs-a", plan="pro")
    _, auth_b = make_tenant("vs-b", plan="business")

    # List built-in styles + quality tiers
    cat = client.get("/v1/visual-styles", headers=auth_a)
    assert cat.status_code == 200, cat.text
    body = cat.json()
    slugs = {s["slug"] for s in body["styles"]}
    assert {"anime", "watercolor", "claymation", "cinematic"} <= slugs
    assert [t["id"] for t in body["tiers"]] == ["standard", "high", "ultra"]

    # Negative: cannot create a custom style colliding with a built-in slug
    collide = client.post(
        "/v1/visual-styles",
        json={"slug": "anime", "name": "Dup Anime", "prompt_suffix": "cel shaded"},
        headers=auth_a,
    )
    assert collide.status_code == 422

    # Create tenant-owned custom visual style
    created = client.post(
        "/v1/visual-styles",
        json={
            "slug": "studio-noir",
            "name": "Studio Noir",
            "description": "High-contrast monochrome ink",
            "prompt_suffix": "chiaroscuro noir ink illustration, stark shadows",
            "negative_prompt": "pastel, bright neon",
            "default_quality_tier": "high",
        },
        headers=auth_a,
    )
    assert created.status_code == 201, created.text
    style_obj = created.json()
    style_id = style_obj["id"]
    assert style_obj["origin"] == "tenant"
    assert style_obj["slug"] == "studio-noir"
    assert style_obj["default_quality_tier"] == "high"

    # Duplicate slug for same tenant -> 409
    dup = client.post(
        "/v1/visual-styles",
        json={"slug": "studio-noir", "name": "Other", "prompt_suffix": "dark shadows"},
        headers=auth_a,
    )
    assert dup.status_code == 409

    # Tenant isolation: Tenant B gets 404 (never 403) on GET/PATCH/DELETE by UUID or slug
    for resp in (
        client.get(f"/v1/visual-styles/{style_id}", headers=auth_b),
        client.get("/v1/visual-styles/studio-noir", headers=auth_b),
        client.patch(f"/v1/visual-styles/{style_id}", json={"name": "Hijack"}, headers=auth_b),
        client.delete(f"/v1/visual-styles/{style_id}", headers=auth_b),
    ):
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "not_found"

    # Tenant B's listing never exposes Tenant A's custom styles
    cat_b = client.get("/v1/visual-styles?origin=tenant", headers=auth_b)
    assert cat_b.status_code == 200
    assert cat_b.json()["styles"] == []

    # Tenant B gets 404 when referencing Tenant A's custom style UUID in job/estimate/batch
    for path, payload in (
        ("/v1/jobs", {"topic": "Ocean currents", "visual_style": style_id}),
        ("/v1/jobs/estimate", {"topic": "Ocean currents", "visual_style": style_id}),
        ("/v1/batches", {"name": "B1", "topics": ["Ocean currents"], "visual_style": style_id}),
    ):
        r = client.post(path, json=payload, headers=auth_b)
        assert r.status_code == 404, f"{path}: {r.status_code} {r.text}"

    # Tenant B passing Tenant A's private slug gets 422 (no existence leak)
    r_slug_b = client.post("/v1/jobs", json={"topic": "Ocean currents", "visual_style": "studio-noir"}, headers=auth_b)
    assert r_slug_b.status_code == 422

    # Built-in styles cannot be patched or deleted (409)
    assert client.patch("/v1/visual-styles/anime", json={"name": "X"}, headers=auth_a).status_code == 409
    assert client.delete("/v1/visual-styles/anime", headers=auth_a).status_code == 409

    # Tenant A updates and creates a job using the custom style UUID (inherits default_quality_tier="high")
    patched = client.patch(
        f"/v1/visual-styles/{style_id}",
        json={"prompt_suffix": "high contrast 1940s noir cinema frame"},
        headers=auth_a,
    )
    assert patched.status_code == 200
    assert patched.json()["prompt_suffix"] == "high contrast 1940s noir cinema frame"

    job_resp = client.post(
        "/v1/jobs",
        json={"topic": "Mystery in the rain", "visual_style": style_id},
        headers={**auth_a, "Idempotency-Key": "style-idem-1"},
    )
    assert job_resp.status_code == 202, job_resp.text
    job_data = job_resp.json()
    assert job_data["options"]["visual_style"] == "studio-noir"
    assert job_data["options"]["quality_tier"] == "high"
    # Internal snapshot is never leaked in public JobOut.options
    assert "_visual_style_snapshot" not in job_data["options"]

    # Deleting the custom style works for Tenant A and idempotent replay still succeeds
    deleted = client.delete(f"/v1/visual-styles/{style_id}", headers=auth_a)
    assert deleted.status_code == 200
    assert deleted.json()["id"] == style_id
    replay = client.post(
        "/v1/jobs",
        json={"topic": "Mystery in the rain", "visual_style": style_id},
        headers={**auth_a, "Idempotency-Key": "style-idem-1"},
    )
    assert replay.status_code == 202
    assert replay.json()["id"] == job_data["id"]


@pytest.mark.db
def test_api_jobs_aliases_validation_idempotency_presets_and_plan_gating(
    client, make_tenant, monkeypatch, _no_enqueue
) -> None:
    _, auth_free = make_tenant("vs-free", plan="free")
    _, auth_biz = make_tenant("vs-biz", plan="business")

    # Aliases: `style` and `model_tier` accepted by POST /v1/jobs
    r = client.post(
        "/v1/jobs",
        json={"topic": "How coral reefs grow", "style": "claymation", "model_tier": "ultra"},
        headers={**auth_biz, "Idempotency-Key": "alias-1"},
    )
    assert r.status_code == 202, r.text
    assert r.json()["options"] == {"visual_style": "claymation", "quality_tier": "ultra"}

    # Replay with different style or tier -> 409
    assert (
        client.post(
            "/v1/jobs",
            json={"topic": "How coral reefs grow", "style": "anime", "model_tier": "ultra"},
            headers={**auth_biz, "Idempotency-Key": "alias-1"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/v1/jobs",
            json={"topic": "How coral reefs grow", "style": "claymation", "model_tier": "high"},
            headers={**auth_biz, "Idempotency-Key": "alias-1"},
        ).status_code
        == 409
    )

    # Negative validations
    assert (
        client.post(
            "/v1/jobs", json={"topic": "How reefs grow", "visual_style": "nonexistent"}, headers=auth_biz
        ).status_code
        == 422
    )
    assert (
        client.post("/v1/jobs", json={"topic": "How reefs grow", "quality_tier": "mega"}, headers=auth_biz).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/jobs",
            json={"source_upload_id": str(uuid.uuid4()), "visual_style": "anime"},
            headers=auth_biz,
        ).status_code
        == 422
    )

    # Plan-gated tiers via operator settings
    monkeypatch.setenv("VS_FAL_PLAN_TIERS_FREE", "standard")
    get_settings.cache_clear()
    try:
        denied = client.post(
            "/v1/jobs",
            json={"topic": "How clouds form", "visual_style": "anime", "quality_tier": "high"},
            headers=auth_free,
        )
        assert denied.status_code == 403, denied.text
        allowed = client.post(
            "/v1/jobs",
            json={"topic": "How clouds form", "visual_style": "anime", "quality_tier": "standard"},
            headers=auth_free,
        )
        assert allowed.status_code == 202, allowed.text
    finally:
        get_settings.cache_clear()

    # Preset storing visual_style + quality_tier fills job defaults
    pr = client.post(
        "/v1/presets",
        json={
            "kind": "preset",
            "name": "Anime High",
            "config": {"visuals": "ai", "visual_style": "anime", "quality_tier": "high"},
        },
        headers=auth_biz,
    )
    assert pr.status_code == 201, pr.text
    preset_id = pr.json()["id"]
    from_preset = client.post(
        "/v1/jobs",
        json={"topic": "Samurai history", "preset_id": preset_id},
        headers=auth_biz,
    )
    assert from_preset.status_code == 202, from_preset.text
    assert from_preset.json()["options"]["visual_style"] == "anime"
    assert from_preset.json()["options"]["quality_tier"] == "high"

    # Batch and draft render accept visual_style + quality_tier
    batch = client.post(
        "/v1/batches",
        json={
            "name": "Styled Batch",
            "topics": ["Tides", "Moon"],
            "visual_style": "watercolor",
            "quality_tier": "high",
        },
        headers=auth_biz,
    )
    assert batch.status_code == 202, batch.text
    assert all(
        j["options"]["visual_style"] == "watercolor" and j["options"]["quality_tier"] == "high"
        for j in batch.json()["jobs"]
    )

    draft = client.post(
        "/v1/drafts",
        json={"topic": "Stars", "script": "Stars fuse hydrogen into helium deep inside their blazing cores."},
        headers=auth_biz,
    )
    assert draft.status_code == 201, draft.text
    rendered = client.post(
        f"/v1/drafts/{draft.json()['id']}/render",
        json={"visual_style": "cinematic", "quality_tier": "ultra"},
        headers=auth_biz,
    )
    assert rendered.status_code == 202, rendered.text
    assert rendered.json()["options"]["visual_style"] == "cinematic"
    assert rendered.json()["options"]["quality_tier"] == "ultra"


@pytest.mark.db
def test_graphql_and_mcp_parity_with_tenant_isolation(client, make_tenant, _no_enqueue) -> None:
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.client import Client, ClientConfig
    from video_studio.mcp_server import build_server

    _, auth_a = make_tenant("gql-a", plan="business")
    _, auth_b = make_tenant("gql-b", plan="business")

    # GraphQL mutation: create custom visual style for Tenant A
    mut = """
    mutation {
      createVisualStyle(
        slug: "pastel-ink",
        name: "Pastel Ink",
        promptSuffix: "soft pastel ink wash illustration",
        defaultQualityTier: "high"
      ) { id slug origin defaultQualityTier }
    }
    """
    r_create = client.post("/v1/graphql", json={"query": mut}, headers=auth_a)
    assert r_create.status_code == 200, r_create.text
    style_id = r_create.json()["data"]["createVisualStyle"]["id"]
    assert r_create.json()["data"]["createVisualStyle"]["origin"] == "tenant"

    # GraphQL query: Tenant B gets NOT_FOUND for Tenant A's style
    r_iso = client.post(
        "/v1/graphql",
        json={"query": f'query {{ visualStyle(id: "{style_id}") {{ id slug }} }}'},
        headers=auth_b,
    )
    assert r_iso.status_code == 200
    assert r_iso.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"

    # Create job via REST and verify GraphQL Job exposes visualStyle & qualityTier
    j = client.post(
        "/v1/jobs",
        json={"topic": "Origami geometry", "visual_style": "pastel-ink"},
        headers=auth_a,
    ).json()
    r_job = client.post(
        "/v1/graphql",
        json={"query": f'query {{ job(id: "{j["id"]}") {{ id visualStyle qualityTier }} }}'},
        headers=auth_a,
    )
    assert r_job.status_code == 200, r_job.text
    assert r_job.json()["data"]["job"]["visualStyle"] == "pastel-ink"
    assert r_job.json()["data"]["job"]["qualityTier"] == "high"

    # MCP server parity (Tenant A sees style, Tenant B gets not_found error)
    def _mcp_call(headers: dict[str, str], tool: str, **kwargs: Any):
        def factory() -> Client:
            client.headers.update(headers)
            return Client(ClientConfig("http://testserver", headers["Authorization"][7:]), http=client)

        server = build_server(factory)

        async def go():
            async with create_connected_server_and_client_session(server._mcp_server) as session:
                return await session.call_tool(tool, kwargs)

        try:
            return anyio.run(go)
        finally:
            client.headers.pop("Authorization", None)

    listed = json.loads(_mcp_call(auth_a, "list_visual_styles").content[0].text)
    assert any(s["slug"] == "pastel-ink" for s in listed["styles"])
    fetched = json.loads(_mcp_call(auth_a, "get_visual_style", style_id=style_id).content[0].text)
    assert fetched["slug"] == "pastel-ink"

    iso_res = _mcp_call(auth_b, "get_visual_style", style_id=style_id)
    assert iso_res.isError is True
    assert json.loads(iso_res.content[0].text)["error"]["code"] == "not_found"

    mcp_job = json.loads(
        _mcp_call(auth_a, "create_job", topic="Origami cranes", visual_style="watercolor", quality_tier="high")
        .content[0]
        .text
    )
    assert mcp_job["options"]["visual_style"] == "watercolor"
    assert mcp_job["options"]["quality_tier"] == "high"

    deleted = json.loads(_mcp_call(auth_a, "delete_visual_style", style_id=style_id).content[0].text)
    assert deleted["id"] == style_id


# ------------------------------------------------------------------ 3. Real playable MP4 end-to-end render + ffprobe


@pytest.mark.db
def test_end_to_end_styled_fal_job_renders_ffprobe_verified_mp4_with_tier_provenance_and_cap(
    make_tenant, tmp_path: Path, monkeypatch
) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or shutil.which("espeak") is None:
        pytest.skip("ffmpeg, ffprobe, and espeak are required for real MP4 verification")

    from video_studio.db import Job, session_scope
    from video_studio.providers import fal as fal_mod
    from video_studio.storage import job_dir

    fal_log: list[httpx.Request] = []
    clock = _FakeClock()
    http = httpx.Client(transport=_fal_transport(fal_log, png_data=_png_bytes((220, 120, 60))))

    def _mock_fal_client(api_key: str, **_kw: Any) -> FalClient:
        return FalClient(api_key, client=http, poll_interval_s=0.0, sleep=clock.sleep, clock=clock.clock)

    monkeypatch.setattr(fal_mod, "FalClient", _mock_fal_client)

    # Configure fal.ai high tier with a tight per-job cap (enough for 1 image at $0.03/MP -> ~$0.0352,
    # NOT enough for 2 images -> $0.0705 > $0.05), proving both tier provenance AND per-job fal cap enforcement!
    settings = _settings(
        data_dir=tmp_path,
        media_provider="fal",
        fal_api_key="fal-live-mock",
        fal_video_scenes=0,
        fal_high_image_model="fal-ai/flux/dev",
        fal_high_image_price_per_megapixel_usd=0.03,
        fal_max_usd_per_job=0.05,
    )

    tenant_id, _ = make_tenant("mp4-style", plan="business")
    script = (
        "[tiny clay submarine exploring coral reef] Clay submarines glide through warm glowing reefs.\n\n"
        "[miniature clay octopus waving] Friendly clay sea creatures greet travelers below the waves."
    )
    with session_scope() as db:
        job = Job(
            tenant_id=uuid.UUID(tenant_id),
            topic="Claymation Ocean",
            template="bold",
            options={
                "script": script,
                "visuals": "ai",
                "visual_style": "claymation",
                "quality_tier": "high",
            },
        )
        db.add(job)
        db.flush()
        job_id = job.id

    status_val = jobs.execute(job_id, settings, None, True)
    http.close()
    assert status_val == jobs.JobStatus.SUCCEEDED

    out_dir = job_dir(tmp_path, uuid.UUID(tenant_id), job_id)
    mp4 = out_dir / "output.mp4"
    tl_path = out_dir / "timeline.json"
    assert mp4.is_file() and mp4.stat().st_size > 1024
    assert tl_path.is_file()

    # Verify fal.ai received the high-tier model URL and claymation prompt, and stopped at the $0.05 per-job cap
    submits = [r for r in fal_log if r.method == "POST"]
    assert len(submits) == 1, (
        f"expected fal cap ($0.05) to allow 1 high-tier image and block the 2nd, got {len(submits)}"
    )
    assert str(submits[0].url) == "https://queue.fal.run/fal-ai/flux/dev"
    assert visual_styles.BUILTIN_VISUAL_STYLES["claymation"].prompt_suffix in json.loads(submits[0].content)["prompt"]

    # Verify timeline.json provenance records quality_tier, visual_style, and fal model
    tl = json.loads(tl_path.read_text())
    visual_assets = [a for a in tl["assets"] if a["kind"] in ("image", "video")]
    assert len(visual_assets) == 2
    assert visual_assets[0]["provenance"]["source"] == "fal:fal-ai/flux/dev"
    assert visual_assets[0]["provenance"]["model"] == "fal-ai/flux/dev"
    assert visual_assets[0]["provenance"]["visual_style"] == "claymation"
    assert visual_assets[0]["provenance"]["quality_tier"] == "high"
    # Second scene degraded cleanly to procedural after hitting the per-job fal cap
    assert visual_assets[1]["provenance"]["source"] == "procedural"

    # ffprobe verification: 1080x1920, H.264 + AAC, duration within 150ms of timeline
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (v_stream["width"], v_stream["height"]) == (1080, 1920)
    assert v_stream["codec_name"] == "h264"
    assert a_stream["codec_name"] == "aac"
    actual_ms = float(info["format"]["duration"]) * 1000.0
    assert abs(actual_ms - tl["duration_ms"]) <= 150.0

    # Verify job result records visual_style + quality_tier
    with session_scope() as db:
        finished = db.get(Job, job_id)
        assert finished is not None and finished.result is not None
        assert finished.result["visuals"]["visual_style"] == "claymation"
        assert finished.result["visuals"]["quality_tier"] == "high"
        assert finished.result["visuals"]["fal_image_model"] == "fal-ai/flux/dev"
