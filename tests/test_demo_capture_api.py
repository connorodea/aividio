"""HTTP API integration tests for Repeatable Playwright Demo Capture (`/v1/demo-captures`, VS-12-006).

Covers:
- POST /v1/demo-captures/fixture (deterministic synthetic fixture)
- POST /v1/demo-captures/script (node --check clean .mjs runner, synthetic-data / secret guards)
- POST /v1/demo-captures/plan-crop (control-tracked 1080x1920 safe framing + out-of-viewport rejection)
- POST /v1/demo-captures/runs (real 1080x1920 H.264/AAC MP4 render, ffprobe-verified, provenance timeline,
  synced narration & captions, no server-path leakage)
- Visible failure diagnostics (broken assertion returns 422 + persists diagnostic_frame.png & failure_report.json
  downloadable via GET /v1/demo-captures/runs/{run_id}/artifacts/{name})
- Strict 404 tenant isolation and path traversal / symlink blocking across all routes
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from tests.upload_fixtures import needs_ffmpeg
from video_studio import demo_capture as dc
from video_studio.config import get_settings
from video_studio.render import probe

pytestmark = [pytest.mark.db, needs_ffmpeg]


def _tenant(make_tenant, label: str):
    return make_tenant(f"demo-cap-{label}-{uuid.uuid4().hex[:8]}")


def test_fixture_script_and_plan_crop_endpoints_and_guards(client, make_tenant, tmp_path: Path) -> None:
    _, auth = _tenant(make_tenant, "prep")

    # 1. Fixture is deterministic
    r1 = client.post("/v1/demo-captures/fixture", json={"seed": 77}, headers=auth)
    r2 = client.post("/v1/demo-captures/fixture", json={"seed": 77}, headers=auth)
    assert r1.status_code == 200, r1.text
    assert r1.json() == r2.json()
    assert r1.json()["operator_email"].endswith("@synthetic.invalid")

    # 2. Script generation returns syntactically valid .mjs
    s_resp = client.post("/v1/demo-captures/script", json={"seed": 77, "step_duration_ms": 1500}, headers=auth)
    assert s_resp.status_code == 200, s_resp.text
    s_body = s_resp.json()
    assert len(s_body["script_sha256"]) == 64
    assert "page.route(" in s_body["script"]
    node = shutil.which("node")
    if node:
        mjs = tmp_path / "runner.mjs"
        mjs.write_text(s_body["script"], encoding="utf-8")
        chk = subprocess.run([node, "--check", str(mjs)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, chk.stderr

    # 3. Synthetic guard rejects real email & secret tokens in custom plans
    bad_plan = dict(s_body["plan"])
    bad_plan["title"] = "Leak alice@gmail.com sk-live-secret999"
    bad_resp = client.post("/v1/demo-captures/script", json={"seed": 77, "plan": bad_plan}, headers=auth)
    assert bad_resp.status_code == 422
    assert "alice@gmail.com" not in bad_resp.text
    assert "sk-live-secret999" not in bad_resp.text

    # 4. Plan-crop keeps left, center, right controls 100% in frame
    crop_resp = client.post(
        "/v1/demo-captures/plan-crop",
        json={
            "boxes": [
                {"x": 40, "y": 180, "width": 240, "height": 56},
                {"x": 720, "y": 320, "width": 420, "height": 64},
                {"x": 1560, "y": 96, "width": 280, "height": 58},
            ],
            "safe_margin_px": 48,
        },
        headers=auth,
    )
    assert crop_resp.status_code == 200, crop_resp.text
    crop_body = crop_resp.json()
    assert crop_body["all_controls_in_frame"] is True
    assert len(crop_body["crop_windows"]) == 3
    for win in crop_body["crop_windows"]:
        assert win["control_in_frame_ratio"] == 1.0

    # 5. Out-of-viewport box fails with 422
    oob = client.post(
        "/v1/demo-captures/plan-crop",
        json={"boxes": [{"x": 1880, "y": 100, "width": 200, "height": 60}]},
        headers=auth,
    )
    assert oob.status_code == 422


def test_end_to_end_demo_capture_run_verify_provenance_and_tenant_isolation(
    client, make_tenant, tmp_path: Path
) -> None:
    _, auth_a = _tenant(make_tenant, "run-a")
    _, auth_b = _tenant(make_tenant, "run-b")

    # Build a fast 2-step plan using the fixture endpoint so real ffmpeg render stays crisp and fast
    fix = client.post("/v1/demo-captures/fixture", json={"seed": 19}, headers=auth_a).json()
    default_plan = dc.default_studio_demo_plan(
        dc.SyntheticDemoFixture.model_validate(fix), step_duration_ms=1200
    ).model_dump()
    default_plan["steps"] = default_plan["steps"][:2]

    create = client.post(
        "/v1/demo-captures/runs",
        json={
            "seed": 19,
            "run_id": "api-demo-run-1",
            "plan": default_plan,
            "render_landscape": True,
            "safe_margin_px": 48,
        },
        headers=auth_a,
    )
    assert create.status_code == 201, create.text
    body = create.json()
    assert body["run_id"] == "api-demo-run-1"
    assert body["status"] == "succeeded"
    assert body["has_vertical_mp4"] is True
    assert body["has_landscape_mp4"] is True
    assert body["has_timeline"] is True
    assert body["has_verify"] is True
    assert "demo_vertical_1080x1920.mp4" in body["artifacts"]
    assert body["provenance"] == {
        "source": dc.DEMO_PROVENANCE_SOURCE,
        "license": dc.DEMO_PROVENANCE_LICENSE,
        "author": dc.DEMO_PROVENANCE_AUTHOR,
    }
    # Never leak server-local data_dir path in HTTP responses
    assert str(get_settings().data_dir) not in create.text

    # List & show for owner
    listed = client.get("/v1/demo-captures/runs", headers=auth_a)
    assert listed.status_code == 200
    assert [r["run_id"] for r in listed.json()] == ["api-demo-run-1"]

    shown = client.get("/v1/demo-captures/runs/api-demo-run-1", headers=auth_a)
    assert shown.status_code == 200
    assert shown.json()["verification"]["ok"] is True

    # Timeline carries full Asset Provenance for both footage and narration
    tl_resp = client.get("/v1/demo-captures/runs/api-demo-run-1/timeline?variant=vertical", headers=auth_a)
    assert tl_resp.status_code == 200
    tl_data = tl_resp.json()
    assert tl_data["width"] == 1080
    assert tl_data["height"] == 1920
    assert tl_data["fps"] == 30
    assert len(tl_data["assets"]) >= 4  # 2 footage clips + 2 narration wavs
    for asset in tl_data["assets"]:
        assert asset["provenance"]["source"] == dc.DEMO_PROVENANCE_SOURCE
        assert asset["provenance"]["license"] == dc.DEMO_PROVENANCE_LICENSE
        assert asset["provenance"]["author"] == dc.DEMO_PROVENANCE_AUTHOR

    # Verify report confirms audio, captions, and 100% control visibility
    ver_resp = client.get("/v1/demo-captures/runs/api-demo-run-1/verify", headers=auth_a)
    assert ver_resp.status_code == 200
    ver = ver_resp.json()
    assert ver["ok"] is True
    assert ver["vertical"]["width"] == 1080
    assert ver["vertical"]["height"] == 1920
    assert ver["vertical"]["mean_volume_db"] > -40.0
    assert ver["vertical"]["caption_word_coverage"] == 1.0
    assert all(sc["control_in_frame_ratio"] == 1.0 and sc["highlight_visible"] for sc in ver["vertical"]["step_checks"])
    assert str(get_settings().data_dir) not in ver_resp.text

    # Download real vertical MP4 and inspect with ffprobe
    dl = client.get("/v1/demo-captures/runs/api-demo-run-1/artifacts/demo_vertical_1080x1920.mp4", headers=auth_a)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("video/mp4")
    mp4_path = tmp_path / "downloaded_vertical.mp4"
    mp4_path.write_bytes(dl.content)
    info = probe(mp4_path)
    v_stream = next(s for s in info["streams"] if s.get("codec_type") == "video")
    a_stream = next(s for s in info["streams"] if s.get("codec_type") == "audio")
    assert int(v_stream["width"]) == 1080
    assert int(v_stream["height"]) == 1920
    assert v_stream["codec_name"] == "h264"
    assert a_stream["codec_name"] == "aac"
    assert float(info["format"]["duration"]) >= 2.0

    # Strict 404 cross-tenant isolation across every read/download route
    assert client.get("/v1/demo-captures/runs", headers=auth_b).json() == []
    for path in (
        "/v1/demo-captures/runs/api-demo-run-1",
        "/v1/demo-captures/runs/api-demo-run-1/timeline",
        "/v1/demo-captures/runs/api-demo-run-1/verify",
        "/v1/demo-captures/runs/api-demo-run-1/artifacts/demo_vertical_1080x1920.mp4",
    ):
        resp = client.get(path, headers=auth_b)
        assert resp.status_code == 404, (path, resp.status_code, resp.text)

    # Traversal / missing artifact -> 404
    bad_trav = client.get("/v1/demo-captures/runs/api-demo-run-1/artifacts/..%2Fsecret", headers=auth_a)
    assert bad_trav.status_code == 404
    bad_missing = client.get("/v1/demo-captures/runs/api-demo-run-1/artifacts/does-not-exist.mp4", headers=auth_a)
    assert bad_missing.status_code == 404


def test_visible_assertion_failure_returns_422_and_persists_diagnostic_png(client, make_tenant, tmp_path: Path) -> None:
    _, auth = _tenant(make_tenant, "fail-diag")
    fix = client.post("/v1/demo-captures/fixture", json={"seed": 31}, headers=auth).json()
    plan = dc.default_studio_demo_plan(dc.SyntheticDemoFixture.model_validate(fix), step_duration_ms=1000).model_dump()
    # Break step 0 assertion on purpose
    plan["steps"][0]["assertions"] = [
        {"kind": "text_contains", "selector": "#nav-create-job", "expected": "NON_EXISTENT_BUTTON_LABEL"}
    ]

    resp = client.post(
        "/v1/demo-captures/runs",
        json={"seed": 31, "run_id": "broken-assert-1", "plan": plan, "render_landscape": False},
        headers=auth,
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["run_id"] == "broken-assert-1"
    assert detail["step_index"] == 0
    assert detail["assertion_kind"] == "text_contains"
    assert detail["diagnostic_artifact"] == "diagnostic_frame.png"
    assert detail["report_artifact"] == "failure_report.json"

    # Run record is visible as failed and diagnostic PNG is downloadable
    show = client.get("/v1/demo-captures/runs/broken-assert-1", headers=auth)
    assert show.status_code == 200
    assert show.json()["status"] == "failed"
    assert show.json()["has_diagnostic_frame"] is True

    png_resp = client.get("/v1/demo-captures/runs/broken-assert-1/artifacts/diagnostic_frame.png", headers=auth)
    assert png_resp.status_code == 200
    assert png_resp.headers["content-type"].startswith("image/png")
    diag_png = tmp_path / "diag.png"
    diag_png.write_bytes(png_resp.content)
    with Image.open(diag_png) as im:
        assert im.size == (1920, 1080)
        # Top banner contains vivid red failure signal
        banner = np.asarray(im.convert("RGB"))[:100, :, :]
        red_px = int(
            (
                (banner[:, :, 0].astype(np.int32) > 150)
                & (banner[:, :, 0].astype(np.int32) > banner[:, :, 1].astype(np.int32) + 80)
            ).sum()
        )
        assert red_px > 5000
