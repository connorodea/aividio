"""Unit tests for `video-studio colab` CLI group (mocked HTTP, --json purity, error codes)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

JOB_ID = "55555555-5555-4555-8555-555555555555"
SESSION_ID = "colab-l4-abc123456789"

SAMPLE_JOB: dict[str, Any] = {
    "id": JOB_ID,
    "kind": "comfyui_image",
    "model_id": "flux.1-schnell",
    "model_license": "Apache-2.0",
    "gpu_tier": "L4",
    "session_id": SESSION_ID,
    "status": "succeeded",
    "runtime_disconnected": True,
    "compute_units_used": 0.016,
    "estimated_usd_equivalent": 0.0016,
}


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler):
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg: ClientConfig, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://mock.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_colab_cli_all_commands_and_json_purity(monkeypatch, capsys, tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        m, p = request.method, request.url.path
        if m == "GET" and p == "/v1/colab/status":
            return httpx.Response(200, json={"enabled": True, "intended_use": "owner_internal_rd_only"})
        if m == "GET" and p == "/v1/colab/models":
            return httpx.Response(200, json={"models": [{"id": "flux.1-schnell", "spdx_license": "Apache-2.0"}]})
        if m == "GET" and p == "/v1/colab/usage":
            return httpx.Response(200, json={"total_jobs": 1, "total_compute_units": 0.016})
        if m == "GET" and p == "/v1/colab/jobs":
            return httpx.Response(200, json=[SAMPLE_JOB])
        if m == "GET" and p == f"/v1/colab/jobs/{JOB_ID}":
            return httpx.Response(200, json=SAMPLE_JOB)
        if m == "POST" and p == "/v1/colab/jobs/comfyui-image":
            return httpx.Response(201, json=SAMPLE_JOB)
        if m == "POST" and p == "/v1/colab/jobs/comfyui-video":
            return httpx.Response(201, json={**SAMPLE_JOB, "kind": "comfyui_video", "model_id": "wan-2.2-ti2v-5b"})
        if m == "POST" and p == "/v1/colab/jobs/blender-render":
            return httpx.Response(
                201, json={**SAMPLE_JOB, "kind": "blender_cycles", "model_id": "blender-cycles-optix"}
            )
        if m == "POST" and p == f"/v1/colab/sessions/{SESSION_ID}/disconnect":
            return httpx.Response(200, json={"session_id": SESSION_ID, "disconnected": True})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)
    script_file = tmp_path / "scene.py"
    script_file.write_text("bpy.ops.mesh.primitive_cube_add()\n", encoding="utf-8")

    commands = [
        ["colab", "status", "--json"],
        ["colab", "models", "--json"],
        ["colab", "usage", "--json"],
        ["colab", "jobs", "list", "--json"],
        ["colab", "jobs", "show", JOB_ID, "--json"],
        ["colab", "comfyui-image", "--model", "flux.1-schnell", "--prompt", "axolotl", "--gpu", "L4", "--json"],
        ["colab", "comfyui-video", "--model", "wan-2.2-ti2v-5b", "--prompt", "orbit", "--gpu", "L4", "--json"],
        ["colab", "blender-render", "--script", str(script_file), "--gpu", "L4", "--samples", "64", "--json"],
        ["colab", "disconnect", SESSION_ID, "--json"],
    ]

    for argv in commands:
        rc, out, err = _run(argv, capsys)
        assert rc == 0, f"argv={argv} rc={rc} err={err}"
        parsed = json.loads(out)
        assert isinstance(parsed, (dict, list))

    assert len(seen) == len(commands)


def test_colab_cli_disabled_returns_nonzero(monkeypatch, capsys):
    _install_mock_http(
        monkeypatch, lambda req: httpx.Response(503, json={"detail": "Colab GPU compute backend is disabled"})
    )
    rc, out, err = _run(["colab", "comfyui-image", "--prompt", "test", "--json"], capsys)
    assert rc != 0
    assert out == ""
    assert "disabled" in err.lower()
