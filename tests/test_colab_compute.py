"""Tests for owner-only Google Colab GPU compute backend (license gating, session hygiene, API)."""

from __future__ import annotations

import uuid

import pytest

from video_studio import colab_compute as cc
from video_studio.config import Settings, get_settings
from video_studio.db import create_tenant, session_scope

# ---------- Pure unit tests (licensing & workflow audit) ----------


def test_commercial_model_allowlist_and_noncommercial_blocklist():
    schnell = cc.verify_commercial_model("flux.1-schnell", expected_kind="comfyui_image")
    assert schnell.spdx_license == "Apache-2.0"
    assert schnell.commercial_allowed is True

    wan = cc.verify_commercial_model("wan-2.2-ti2v-5b", expected_kind="comfyui_video")
    assert wan.spdx_license == "Apache-2.0"

    # FLUX.1-dev and other non-commercial models must be rejected!
    for forbidden in (
        "flux.1-dev",
        "FLUX.1-dev",
        "black-forest-labs/flux-dev",
        "flux-fill-dev",
        "bria-rmbg-2.0",
        "insightface",
        "unknown-weights",
    ):
        with pytest.raises(cc.ColabLicenseError):
            cc.verify_commercial_model(forbidden)


def test_comfyui_workflow_audit_rejects_paid_crown_nodes_and_flux_dev():
    good_wf = cc.build_comfyui_workflow(
        cc.COLAB_COMMERCIAL_MODELS["flux.1-schnell"],
        prompt="dark moody 1937 zeppelin over storm clouds",
    )
    cc.audit_comfyui_workflow(good_wf)

    with pytest.raises(cc.ColabLicenseError, match="paid external API"):
        cc.audit_comfyui_workflow({"1": {"class_type": "ComfyAPIGenerateNode", "inputs": {"prompt": "hi"}}})

    with pytest.raises(cc.ColabLicenseError, match="forbidden non-commercial"):
        cc.audit_comfyui_workflow({"1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux1-dev.safetensors"}}})


@pytest.mark.db
def test_colab_session_hygiene_disconnects_even_on_execution_failure(database):
    disconnected_sessions: list[str] = []

    class FailingMockAdapter:
        def connect(self, *, gpu_tier, mcp_url):
            return {"session_id": "colab-l4-failtest01", "gpu_tier": gpu_tier, "gpu_verified": True}

        def execute(self, *, session_id, kind, payload):
            raise RuntimeError("Simulated CUDA OOM on Colab L4")

        def disconnect_and_delete(self, *, session_id):
            disconnected_sessions.append(session_id)
            return {
                "session_id": session_id,
                "disconnected": True,
                "runtime_deleted": True,
                "hygiene_status": "disconnected_and_deleted",
            }

    cfg = Settings(colab_enabled=True, colab_auto_disconnect=True)
    with session_scope() as db:
        tenant, _ = create_tenant(db, f"colab-hyg-{uuid.uuid4().hex[:8]}", plan="pro")
        row = cc.run_colab_job(
            db,
            tenant.id,
            kind="comfyui_image",
            model_id="flux.1-schnell",
            prompt="test prompt",
            settings=cfg,
            adapter=FailingMockAdapter(),
        )
        assert row.status == "failed"
        assert "CUDA OOM" in (row.error or "")
        # Even though execute() raised, the runtime WAS disconnected & deleted!
        assert disconnected_sessions == ["colab-l4-failtest01"]
        assert row.runtime_disconnected is True
        assert row.hygiene_status == "disconnected_and_deleted"
        assert row.compute_units_used > 0


@pytest.mark.db
def test_colab_api_owner_gate_licensing_jobs_and_isolation(client, make_tenant, monkeypatch):
    tenant_a, auth_a = make_tenant(f"colab-owner-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"colab-other-{uuid.uuid4().hex[:8]}")

    # Default: VS_COLAB_ENABLED is OFF -> status reports disabled, execution returns 503
    monkeypatch.setenv("VS_COLAB_ENABLED", "false")
    get_settings.cache_clear()
    st = client.get("/v1/colab/status", headers=auth_a)
    assert st.status_code == 200
    assert st.json()["enabled"] is False
    assert st.json()["multi_tenant_customer_serving_allowed"] is False
    assert st.json()["intended_use"] == "owner_internal_rd_only"

    off_resp = client.post(
        "/v1/colab/jobs/comfyui-image",
        json={"model_id": "flux.1-schnell", "prompt": "curious axolotl"},
        headers=auth_a,
    )
    assert off_resp.status_code == 503

    # Enable ONLY for owner tenant_a
    monkeypatch.setenv("VS_COLAB_ENABLED", "true")
    monkeypatch.setenv("VS_COLAB_OWNER_TENANT_IDS", f'["{tenant_a}"]')
    get_settings.cache_clear()

    try:
        # Non-owner tenant B gets 403
        forb = client.post(
            "/v1/colab/jobs/comfyui-image",
            json={"model_id": "flux.1-schnell", "prompt": "curious axolotl"},
            headers=auth_b,
        )
        assert forb.status_code == 403

        # Non-commercial FLUX.1-dev rejected 422 even for owner
        bad_lic = client.post(
            "/v1/colab/jobs/comfyui-image",
            json={"model_id": "flux.1-dev", "prompt": "curious axolotl"},
            headers=auth_a,
        )
        assert bad_lic.status_code == 422

        # Verified Apache-2.0 FLUX.1-schnell succeeds with auto-disconnect
        ok_img = client.post(
            "/v1/colab/jobs/comfyui-image",
            json={"model_id": "flux.1-schnell", "prompt": "curious axolotl on smooth stone", "gpu_tier": "L4"},
            headers=auth_a,
        )
        assert ok_img.status_code == 201, ok_img.text
        job_img = ok_img.json()
        assert job_img["model_license"] == "Apache-2.0"
        assert job_img["runtime_disconnected"] is True
        assert job_img["compute_units_used"] > 0

        # Verified Apache-2.0 Wan 2.2 video succeeds
        ok_vid = client.post(
            "/v1/colab/jobs/comfyui-video",
            json={"model_id": "wan-2.2-ti2v-5b", "prompt": "axolotl swims through warm glow", "gpu_tier": "L4"},
            headers=auth_a,
        )
        assert ok_vid.status_code == 201, ok_vid.text

        # Headless Blender Cycles OptiX render succeeds
        ok_bl = client.post(
            "/v1/colab/jobs/blender-render",
            json={"blender_script": "bpy.ops.mesh.primitive_uv_sphere_add()", "gpu_tier": "L4", "samples": 64},
            headers=auth_a,
        )
        assert ok_bl.status_code == 201, ok_bl.text
        assert ok_bl.json()["runtime_disconnected"] is True

        # Cross-tenant job lookup is 404
        assert client.get(f"/v1/colab/jobs/{job_img['id']}", headers=auth_b).status_code == 404
        assert client.get(f"/v1/colab/jobs/{job_img['id']}", headers=auth_a).status_code == 200

        # Models catalog & usage summary
        models = client.get("/v1/colab/models", headers=auth_a)
        assert models.status_code == 200
        assert any(m["id"] == "flux.1-schnell" for m in models.json()["models"])

        usage = client.get("/v1/colab/usage", headers=auth_a)
        assert usage.status_code == 200
        assert usage.json()["total_jobs"] == 3
        assert usage.json()["active_undisconnected_sessions"] == 0

        # Manual disconnect route
        disc = client.post(f"/v1/colab/sessions/{job_img['session_id']}/disconnect", headers=auth_a)
        assert disc.status_code == 200
        assert disc.json()["disconnected"] is True
    finally:
        get_settings.cache_clear()
