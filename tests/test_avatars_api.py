"""API, GraphQL, MCP, and cross-tenant isolation integration tests for Talking AI Avatar Presenters (VS-10-004)."""

from __future__ import annotations

import base64
import io
import json
import shutil
import uuid
from pathlib import Path
from unittest import mock

import anyio
import pytest
from PIL import Image

from video_studio import avatars as av
from video_studio.client import Client, ClientConfig
from video_studio.mcp_server import build_server

pytestmark = pytest.mark.db


def _portrait_b64() -> str:
    img = Image.new("RGB", (192, 192), (56, 112, 168))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _consent_body(**overrides) -> dict:
    base = {
        "subject_name": "Jordan Patel",
        "attested_by": "Jordan Patel",
        "attested_at": "2026-12-13T12:00:00Z",
        "scope": "Written consent for commercial AI talking avatar videos on this workspace.",
        "confirmed": True,
    }
    base.update(overrides)
    return base


def _tenant(make_tenant, label: str):
    return make_tenant(f"avatars-{label}-{uuid.uuid4().hex[:8]}")


def test_stock_catalog_and_providers_routes(client, make_tenant):
    _, auth = _tenant(make_tenant, "catalog")

    stock = client.get("/v1/avatars/stock", headers=auth)
    assert stock.status_code == 200
    items = stock.json()
    assert len(items) >= 6
    assert all(i["commercial_output_allowed"] is True for i in items)
    assert all(i["is_real_person"] is False for i in items)

    one = client.get("/v1/avatars/stock/aria-studio", headers=auth)
    assert one.status_code == 200
    assert one.json()["id"] == "aria-studio"

    missing = client.get("/v1/avatars/stock/nonexistent-slug", headers=auth)
    assert missing.status_code == 404

    provs = client.get("/v1/avatars/providers", headers=auth)
    assert provs.status_code == 200
    by_id = {p["id"]: p for p in provs.json()}
    assert by_id["native_lipsync"]["commercial_output_allowed"] is True
    assert by_id["native_lipsync"]["configured"] is True
    assert by_id["musetalk_http"]["configured"] is False
    assert by_id["heygen_api"]["configured"] is False


def test_negative_policy_consent_license_ssrf_and_impersonation(client, make_tenant):
    _, auth = _tenant(make_tenant, "neg")

    # 1. Non-commercial lip-sync models rejected (422)
    for bad_provider in ("wav2lip", "sadtalker"):
        resp = client.post(
            "/v1/avatars/scenes",
            json={
                "avatar_id": "aria-studio",
                "title": "Blocked Provider",
                "script": "This should be rejected.",
                "lipsync_provider": bad_provider,
            },
            headers=auth,
        )
        assert resp.status_code == 422, resp.text
        assert "non-commercial" in resp.text.lower()

    # 2. Custom avatar without consent attestation or unconfirmed consent -> 422
    no_consent = client.post(
        "/v1/avatars/custom",
        json={
            "name": "Jordan",
            "image_base64": _portrait_b64(),
            "license_attestation": "Owned studio photo for commercial use",
        },
        headers=auth,
    )
    assert no_consent.status_code == 422

    unconfirmed = client.post(
        "/v1/avatars/custom",
        json={
            "name": "Jordan",
            "image_base64": _portrait_b64(),
            "license_attestation": "Owned studio photo for commercial use",
            "consent_attestation": _consent_body(confirmed=False),
        },
        headers=auth,
    )
    assert unconfirmed.status_code == 422

    # 3. Public-figure impersonation rejected on custom avatar AND on avatar scene -> 422
    imp_custom = client.post(
        "/v1/avatars/custom",
        json={
            "name": "Elon Musk Clone",
            "image_base64": _portrait_b64(),
            "license_attestation": "Owned studio photo for commercial use",
            "consent_attestation": _consent_body(),
        },
        headers=auth,
    )
    assert imp_custom.status_code == 422
    assert "impersonation" in imp_custom.text.lower()

    imp_scene = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": "aria-studio",
            "title": "Deepfake of Taylor Swift",
            "script": "Hello everyone.",
        },
        headers=auth,
    )
    assert imp_scene.status_code == 422

    # 4. Cloned voicebox voice without voice_consent_attestation -> 422
    no_voice_consent = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": "aria-studio",
            "title": "Voicebox No Consent",
            "script": "Hello from cloned voice.",
            "voice": "voicebox:my-voice-1",
        },
        headers=auth,
    )
    assert no_voice_consent.status_code == 422
    assert "voice_consent_attestation" in no_voice_consent.text

    # 5. Watermark missing AI/synthetic disclosure -> 422
    bad_wm = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": "aria-studio",
            "title": "Hidden AI",
            "script": "Hello world.",
            "watermark_text": "Official Studio Broadcast",
        },
        headers=auth,
    )
    assert bad_wm.status_code == 422

    # 6. SSRF / non-HTTPS external provider URL rejected -> 422
    for bad_url in ("http://lipsync.example.com", "https://127.0.0.1:8443", "https://169.254.169.254"):
        ssrf = client.put(
            "/v1/avatars/providers/musetalk_http",
            json={"base_url": bad_url, "approved_for_live_calls": True},
            headers=auth,
        )
        assert ssrf.status_code == 422, f"expected 422 for {bad_url}, got {ssrf.status_code}: {ssrf.text}"

    # 7. External provider render without credentials -> 403
    ext_scene = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": "aria-studio",
            "title": "Needs Credentials",
            "script": "Hello from HeyGen.",
            "lipsync_provider": "heygen_api",
        },
        headers=auth,
    )
    assert ext_scene.status_code == 201
    assert ext_scene.json()["estimate"]["cost_usd"] is None  # no hard-coded price
    blocked = client.post(f"/v1/avatars/scenes/{ext_scene.json()['id']}/render", json={}, headers=auth)
    assert blocked.status_code == 403


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_full_avatar_render_flow_mp4_verification_and_tenant_isolation(
    client, make_tenant, tmp_path: Path, monkeypatch
):
    _, auth_a = _tenant(make_tenant, "iso-a")
    _, auth_b = _tenant(make_tenant, "iso-b")

    # Tenant A creates a custom consented avatar
    custom_resp = client.post(
        "/v1/avatars/custom",
        json={
            "name": "Jordan Host",
            "description": "In-house studio presenter",
            "image_base64": _portrait_b64(),
            "license_attestation": "Owned in-house corporate studio portrait",
            "consent_attestation": _consent_body(),
            "voice_id": "af_bella",
        },
        headers=auth_a,
    )
    assert custom_resp.status_code == 201, custom_resp.text
    custom_id = custom_resp.json()["id"]
    assert custom_resp.json()["consent_attestation"]["confirmed"] is True

    # Tenant A creates a stock avatar scene (1080x1920 default) and renders it to real MP4
    scene_resp = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": "aria-studio",
            "title": "Weekly Product Update",
            "script": "Welcome back. Today we ship talking AI avatars with full disclosure metadata.",
            "lipsync_provider": "native_lipsync",
        },
        headers=auth_a,
    )
    assert scene_resp.status_code == 201, scene_resp.text
    scene_id = scene_resp.json()["id"]
    assert scene_resp.json()["scene_type"] == "avatar"
    assert scene_resp.json()["lipsync_license"] == "Apache-2.0"

    # Update scene title
    patched = client.patch(
        f"/v1/avatars/scenes/{scene_id}",
        json={"title": "Weekly Product Update v2"},
        headers=auth_a,
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Weekly Product Update v2"

    # Render real playable 1080x1920 MP4 through HTTP API
    rendered = client.post(f"/v1/avatars/scenes/{scene_id}/render", json={}, headers=auth_a)
    assert rendered.status_code == 200, rendered.text
    rdata = rendered.json()
    assert rdata["scene"]["status"] == "rendered"
    assert rdata["probe"]["width"] == 1080
    assert rdata["probe"]["height"] == 1920
    assert rdata["probe"]["video_codec"] == "h264"
    assert rdata["probe"]["audio_codec"] == "aac"
    assert rdata["scene"]["disclosure"]["ai_generated"] is True
    assert rdata["scene"]["disclosure"]["watermark_applied"] is True
    assert rdata["scene"]["provenance"]["commercial_output_allowed"] is True

    # Download MP4 artifact via HTTP and verify independently with ffprobe
    dl = client.get(f"/v1/avatars/scenes/{scene_id}/artifacts/output.mp4", headers=auth_a)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("video/mp4")
    saved_mp4 = tmp_path / "downloaded_avatar.mp4"
    saved_mp4.write_bytes(dl.content)
    probe = av.probe_avatar_mp4(saved_mp4)
    assert (probe["width"], probe["height"]) == (1080, 1920)
    assert probe["format_tags"].get("ai_generated") == "true"
    assert "ai-generated" in probe["format_tags"].get("comment", "").lower()

    # Inspect disclosure endpoint + metadata.json artifact
    disc = client.get(f"/v1/avatars/scenes/{scene_id}/disclosure", headers=auth_a)
    assert disc.status_code == 200
    assert disc.json()["ai_generated"] is True
    assert disc.json()["disclosure"]["disclosed"] is True
    meta_dl = client.get(f"/v1/avatars/scenes/{scene_id}/artifacts/metadata.json", headers=auth_a)
    assert meta_dl.status_code == 200
    assert json.loads(meta_dl.content)["ai_generated"] is True

    # Custom avatar scene also renders cleanly
    custom_scene = client.post(
        "/v1/avatars/scenes",
        json={
            "avatar_id": custom_id,
            "title": "Custom Presenter Clip",
            "script": "Hello from our consented custom avatar.",
            "width": 360,
            "height": 640,
            "fps": 20,
        },
        headers=auth_a,
    )
    assert custom_scene.status_code == 201
    custom_render = client.post(f"/v1/avatars/scenes/{custom_scene.json()['id']}/render", json={}, headers=auth_a)
    assert custom_render.status_code == 200
    assert custom_render.json()["scene"]["disclosure"]["consent_recorded"] is True

    # Async job queuing also works (with worker.enqueue mocked)
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    queued = client.post(
        f"/v1/avatars/scenes/{scene_id}/render",
        json={"async_job": True},
        headers=auth_a,
    )
    assert queued.status_code == 200
    assert queued.json()["job_id"] is not None
    assert queued.json()["scene"]["status"] == "queued"

    # ---------- Strict cross-tenant isolation: Tenant B gets 404 for EVERY Tenant A resource ----------
    for resp in (
        client.get(f"/v1/avatars/custom/{custom_id}", headers=auth_b),
        client.delete(f"/v1/avatars/custom/{custom_id}", headers=auth_b),
        client.post(
            "/v1/avatars/scenes",
            json={"avatar_id": custom_id, "title": "Steal", "script": "Unauthorized use."},
            headers=auth_b,
        ),
        client.get(f"/v1/avatars/scenes/{scene_id}", headers=auth_b),
        client.patch(f"/v1/avatars/scenes/{scene_id}", json={"title": "Hacked"}, headers=auth_b),
        client.delete(f"/v1/avatars/scenes/{scene_id}", headers=auth_b),
        client.post(f"/v1/avatars/scenes/{scene_id}/render", json={}, headers=auth_b),
        client.get(f"/v1/avatars/scenes/{scene_id}/disclosure", headers=auth_b),
        client.get(f"/v1/avatars/scenes/{scene_id}/artifacts/output.mp4", headers=auth_b),
    ):
        assert resp.status_code == 404, (
            f"expected 404 for cross-tenant {resp.request.method} {resp.request.url}, got {resp.status_code}"
        )

    assert client.get("/v1/avatars/custom", headers=auth_b).json() == []
    assert client.get("/v1/avatars/scenes", headers=auth_b).json() == []

    # Provider connection isolation
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda h, p: ["93.184.216.34"])
    cfg_a = client.put(
        "/v1/avatars/providers/musetalk_http",
        json={
            "base_url": "https://musetalk.example.com",
            "api_key": "secret-a",
            "approved_for_live_calls": True,
            "cost_per_minute_usd": 0.20,
        },
        headers=auth_a,
    )
    assert cfg_a.status_code == 200
    assert cfg_a.json()["configured"] is True
    assert client.delete("/v1/avatars/providers/musetalk_http", headers=auth_b).status_code == 404
    assert client.delete("/v1/avatars/providers/musetalk_http", headers=auth_a).status_code == 204

    # Cleanup
    assert client.delete(f"/v1/avatars/scenes/{scene_id}", headers=auth_a).status_code == 204
    assert client.delete(f"/v1/avatars/custom/{custom_id}", headers=auth_a).status_code == 204


def test_graphql_and_mcp_parity_for_avatars(client, make_tenant):
    _, auth_a = _tenant(make_tenant, "gql-a")
    _, auth_b = _tenant(make_tenant, "gql-b")

    # GraphQL stockAvatars + createAvatarScene + avatarSceneDisclosure + cross-tenant 404
    q_stock = client.post(
        "/v1/graphql",
        json={"query": "{ stockAvatars { id name license commercialOutputAllowed } }"},
        headers=auth_a,
    )
    assert q_stock.status_code == 200
    assert not q_stock.json().get("errors")
    assert len(q_stock.json()["data"]["stockAvatars"]) >= 6

    m_create = client.post(
        "/v1/graphql",
        json={
            "query": """
            mutation {
              createAvatarScene(
                avatarId: "aria-studio"
                title: "GraphQL Presenter"
                script: "Hello from GraphQL avatar scene."
              ) {
                id
                avatarId
                sceneType
                lipsyncProvider
                lipsyncLicense
                commercialOutputAllowed
              }
            }
            """
        },
        headers=auth_a,
    )
    assert m_create.status_code == 200
    assert not m_create.json().get("errors"), m_create.text
    gql_scene_id = m_create.json()["data"]["createAvatarScene"]["id"]
    assert m_create.json()["data"]["createAvatarScene"]["sceneType"] == "avatar"

    # Cross-tenant GraphQL read fails with NOT_FOUND (404)
    q_other = client.post(
        "/v1/graphql",
        json={"query": f'{{ avatarScene(id: "{gql_scene_id}") {{ id title }} }}'},
        headers=auth_b,
    )
    assert q_other.status_code == 200
    assert q_other.json()["errors"][0]["extensions"]["status"] == 404

    # MCP round-trip over real API
    from mcp.shared.memory import create_connected_server_and_client_session

    def _factory(hdrs):
        def make() -> Client:
            cfg = ClientConfig("http://testserver", hdrs["Authorization"][7:])
            client.headers.update(hdrs)
            return Client(cfg, http=client)

        return make

    server_a = build_server(_factory(auth_a))
    server_b = build_server(_factory(auth_b))

    async def _run_mcp():
        async with create_connected_server_and_client_session(server_a._mcp_server) as s_a:
            res = await s_a.call_tool("get_avatar_scene_disclosure", {"scene_id": gql_scene_id})
            assert not res.isError
            disc = json.loads(res.content[0].text)
            assert disc["ai_generated"] is True
        async with create_connected_server_and_client_session(server_b._mcp_server) as s_b:
            res = await s_b.call_tool("get_avatar_scene", {"scene_id": gql_scene_id})
            assert res.isError
            err = json.loads(res.content[0].text)["error"]
            assert err["status"] == 404 and err["code"] == "not_found"

    try:
        anyio.run(_run_mcp)
    finally:
        client.headers.pop("Authorization", None)
