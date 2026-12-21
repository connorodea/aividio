"""Tests for `video-studio model3d status | eval | shot`, Client HTTP methods, FastAPI routes, and MCP tools."""

from __future__ import annotations

import base64
import io
import json
import struct
import uuid
from pathlib import Path
from unittest import mock

import anyio
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import api, cli, model3d_api, sculta
from video_studio.client import Client, ClientConfig, ClientError
from video_studio.graphics.render import GraphicsRenderError, RenderResult

STATUS_PAYLOAD = {
    "sculta": {
        "available": True,
        "detail": "sculta-3d@0.4.6 (/opt/sculta/node_modules/sculta-3d/bin/sculta.mjs)",
        "pinned_version": "0.4.6",
        "pinned_tag": "v0.4.6",
        "license": "GPL-3.0-or-later (external subprocess only)",
    },
    "shot_renderer": {"available": True, "detail": ""},
    "outputs": ["3mf", "glb", "obj", "png", "step", "stl", "svg"],
    "moves": ["turntable", "dolly", "orbit", "reveal"],
    "lighting_presets": ["studio", "dramatic", "warm", "cool", "flat"],
}


def _sample_glb() -> bytes:
    positions = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": len(positions)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(positions)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    jb = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    while len(jb) % 4:
        jb += b" "
    total = 12 + 8 + len(jb) + 8 + len(positions)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<II", len(jb), 0x4E4F534A)
        + jb
        + struct.pack("<II", len(positions), 0x004E4942)
        + positions
    )


EVAL_PAYLOAD = {
    "ok": True,
    "runner": "sculta-3d@0.4.6",
    "inspect": {"ok": True, "parts": {"flange": {"watertight": True, "verts": 330, "faces": 676}}},
    "lint": {"clean": True, "findings": []},
    "artifacts": {
        "glb_b64": base64.b64encode(_sample_glb()).decode("ascii"),
        "png_b64": base64.b64encode(b"\x89PNG\r\n\x1a\npreview").decode("ascii"),
        "svg_b64": base64.b64encode(b"<svg viewBox='0 0 100 100'></svg>").decode("ascii"),
    },
    "sizes": {"glb": len(_sample_glb()), "png": 15, "svg": 33},
    "sha256": {"glb": "a" * 64, "png": "b" * 64, "svg": "c" * 64},
}

SHOT_PAYLOAD = {
    "ok": True,
    "move": "turntable",
    "lighting": "studio",
    "width": 1080,
    "height": 1080,
    "fps": 30,
    "frames": 180,
    "duration_s": 6.0,
    "size_bytes": 12,
    "sha256": "d" * 64,
    "mp4_b64": base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii"),
}


# ---------- CLI tests (mocked Client matching tests/test_cli_*.py) ----------


def test_cli_model3d_status_table(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(model3d_status=STATUS_PAYLOAD))
    assert cli.main(["model3d", "status"]) == 0
    assert fake.calls == [("model3d_status", (), {})]
    out = _out(console)
    assert "sculta" in out and "shot_renderer" in out


def test_cli_model3d_status_json(use_client, capsys):  # noqa: F811
    use_client(FakeClient(model3d_status=STATUS_PAYLOAD))
    assert cli.main(["model3d", "status", "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == STATUS_PAYLOAD


def test_cli_model3d_status_error_returns_1(capsys, use_client):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(model3d_status=ClientError("HTTP 503: down", status=503)))
    assert cli.main(["model3d", "status", "--json"]) == cli_output.EXIT_SERVER
    assert "HTTP 503" in capsys.readouterr().err


def test_cli_model3d_eval_writes_outputs_and_json(tmp_path, capsys, use_client):  # noqa: F811
    pipe_file = tmp_path / "flange.pipe"
    pipe_file.write_text("flange = box(4, 2, 0.4)\n", encoding="utf-8")
    out_glb = tmp_path / "out" / "flange.glb"
    out_png = tmp_path / "out" / "flange.png"
    out_svg = tmp_path / "out" / "flange.svg"

    fake = use_client(FakeClient(model3d_eval=EVAL_PAYLOAD))
    rc = cli.main(
        [
            "model3d",
            "eval",
            str(pipe_file),
            "--out",
            str(out_glb),
            "--render",
            str(out_png),
            "--draw",
            str(out_svg),
            "--critique",
            "--json",
        ]
    )
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert parsed["inspect"]["parts"]["flange"]["watertight"] is True
    assert parsed["lint"]["clean"] is True
    assert out_glb.read_bytes()[:4] == b"glTF"
    assert out_png.read_bytes().startswith(b"\x89PNG")
    assert out_svg.read_bytes().startswith(b"<svg")
    method, args, kwargs = fake.calls[0]
    assert method == "model3d_eval"
    assert args == ("flange = box(4, 2, 0.4)\n",)
    assert kwargs["outputs"] == ["glb", "png", "svg"]
    assert kwargs["strict"] is True
    assert kwargs["critique"] is True


def test_cli_model3d_eval_reads_stdin(monkeypatch, capsys, use_client):  # noqa: F811
    monkeypatch.setattr("sys.stdin", io.StringIO("a = box(1, 1, 1)\n"))
    fake = use_client(FakeClient(model3d_eval={**EVAL_PAYLOAD, "artifacts": {}}))
    assert cli.main(["model3d", "eval", "-", "--no-strict", "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert fake.calls[0][2]["strict"] is False
    assert fake.calls[0][2]["outputs"] == []


def test_cli_model3d_eval_errors_return_nonzero(tmp_path, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(model3d_eval=EVAL_PAYLOAD))
    assert cli.main(["model3d", "eval", str(tmp_path / "missing.pipe")]) == 1
    assert "not found" in capsys.readouterr().err
    assert fake.calls == []

    pipe_file = tmp_path / "x.pipe"
    pipe_file.write_text("a = box(1,1,1)\n", encoding="utf-8")
    assert cli.main(["model3d", "eval", str(pipe_file), "--out", str(tmp_path / "x.exe")]) == 1
    assert "--out extension" in capsys.readouterr().err

    existing = tmp_path / "exists.glb"
    existing.write_bytes(b"old")
    assert cli.main(["model3d", "eval", str(pipe_file), "--out", str(existing)]) == 1
    assert "--yes" in capsys.readouterr().err
    assert existing.read_bytes() == b"old"

    # With --yes, overwrites without prompting.
    assert cli.main(["model3d", "eval", str(pipe_file), "--out", str(existing), "--yes", "--json"]) == 0
    assert existing.read_bytes()[:4] == b"glTF"


def test_cli_model3d_shot_writes_mp4_and_json(tmp_path, capsys, use_client):  # noqa: F811
    glb_file = tmp_path / "flange.glb"
    glb_bytes = _sample_glb()
    glb_file.write_bytes(glb_bytes)
    out_mp4 = tmp_path / "shot.mp4"

    fake = use_client(FakeClient(model3d_shot=SHOT_PAYLOAD))
    rc = cli.main(
        [
            "model3d",
            "shot",
            str(glb_file),
            "--move",
            "turntable",
            "--lighting",
            "dramatic",
            "--seconds",
            "6",
            "-o",
            str(out_mp4),
            "--json",
        ]
    )
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert parsed["move"] == "turntable"
    assert parsed["frames"] == 180
    assert Path(parsed["path"]) == out_mp4
    assert out_mp4.read_bytes().startswith(b"\x00\x00\x00\x18ftyp")
    method, args, kwargs = fake.calls[0]
    assert method == "model3d_shot"
    assert args == (glb_bytes,)
    assert kwargs["move"] == "turntable"
    assert kwargs["lighting"] == "dramatic"
    assert kwargs["seconds"] == 6.0


def test_cli_model3d_shot_errors_return_nonzero(tmp_path, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(model3d_shot=SHOT_PAYLOAD))
    assert cli.main(["model3d", "shot", str(tmp_path / "nope.glb"), "-o", str(tmp_path / "s.mp4")]) == 1
    assert "not found" in capsys.readouterr().err
    assert fake.calls == []

    bad = tmp_path / "bad.glb"
    bad.write_bytes(b"not-a-glb")
    assert cli.main(["model3d", "shot", str(bad), "-o", str(tmp_path / "s.mp4")]) == 1
    assert "valid GLB" in capsys.readouterr().err

    good = tmp_path / "good.glb"
    good.write_bytes(_sample_glb())
    assert cli.main(["model3d", "shot", str(good), "-o", str(tmp_path / "s.avi")]) == 1
    assert ".mp4" in capsys.readouterr().err


# ---------- Client HTTP transport tests ----------


def test_client_model3d_http_calls():
    seen: list[tuple[str, str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        seen.append((req.method, req.url.path, body))
        if req.url.path == "/v1/model3d/status":
            return httpx.Response(200, json=STATUS_PAYLOAD)
        if req.url.path == "/v1/model3d/eval":
            return httpx.Response(200, json=EVAL_PAYLOAD)
        if req.url.path == "/v1/model3d/shot":
            return httpx.Response(200, json=SHOT_PAYLOAD)
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")
    c = Client(ClientConfig("http://testserver", "vs_test"), http=http)

    assert c.model3d_status() == STATUS_PAYLOAD
    assert c.model3d_eval("a = box(1,1,1)", outputs=["glb"], strict=True)["ok"] is True
    assert c.model3d_shot(_sample_glb(), move="orbit", seconds=3.0)["frames"] == 180
    assert [s[:2] for s in seen] == [
        ("GET", "/v1/model3d/status"),
        ("POST", "/v1/model3d/eval"),
        ("POST", "/v1/model3d/shot"),
    ]
    assert seen[1][2]["pipe_source"] == "a = box(1,1,1)"
    assert seen[2][2]["move"] == "orbit"
    assert base64.b64decode(seen[2][2]["glb_b64"]) == _sample_glb()


# ---------- FastAPI /v1/model3d/* route tests ----------


def _test_app():
    app = FastAPI()
    app.include_router(model3d_api.router)
    app.dependency_overrides[api.current_tenant] = lambda: uuid.UUID("00000000-0000-4000-8000-000000000001")
    return TestClient(app)


def test_api_model3d_requires_bearer_auth():
    app = FastAPI()
    app.include_router(model3d_api.router)
    tc = TestClient(app)
    assert tc.get("/v1/model3d/status").status_code == 401
    assert tc.post("/v1/model3d/eval", json={"pipe_source": "a = box(1,1,1)"}).status_code == 401
    assert tc.post("/v1/model3d/shot", json={"glb_b64": base64.b64encode(_sample_glb()).decode()}).status_code == 401


def test_api_model3d_routes_status_eval_and_shot(monkeypatch):
    monkeypatch.setattr(sculta, "available", lambda: (True, "sculta-3d@0.4.6"))
    monkeypatch.setattr(model3d_api, "shot_renderer_status", lambda: (True, ""))
    tc = _test_app()

    r = tc.get("/v1/model3d/status")
    assert r.status_code == 200
    assert r.json()["sculta"]["available"] is True

    monkeypatch.setattr(
        sculta,
        "eval",
        lambda *_a, **_kw: sculta.ScultaEvalResult(
            ok=True,
            runner="sculta-3d@0.4.6",
            outputs={"glb": _sample_glb()},
            inspect={"ok": True, "parts": {"a": {"watertight": True}}},
            lint={"clean": True, "findings": []},
        ),
    )
    r = tc.post("/v1/model3d/eval", json={"pipe_source": "a = box(1,1,1)", "outputs": ["glb"]})
    assert r.status_code == 200
    assert base64.b64decode(r.json()["artifacts"]["glb_b64"]) == _sample_glb()

    # Unavailable Sculta -> 503
    monkeypatch.setattr(sculta, "eval", mock.Mock(side_effect=sculta.ScultaUnavailableError("missing sculta")))
    assert tc.post("/v1/model3d/eval", json={"pipe_source": "a = box(1,1,1)"}).status_code == 503

    # Shot route -> 200 with mocked Chromium render
    def fake_render(_glb: bytes, out_path: Path, **_kw) -> RenderResult:
        out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return RenderResult(path=out_path, frames=90, width=1080, height=1080, fps=30)

    monkeypatch.setattr(model3d_api, "render_glb_shot", fake_render)
    r = tc.post(
        "/v1/model3d/shot",
        json={
            "glb_b64": base64.b64encode(_sample_glb()).decode("ascii"),
            "move": "turntable",
            "seconds": 3.0,
        },
    )
    assert r.status_code == 200
    assert r.json()["frames"] == 90

    # Invalid base64 or bad GLB -> 422
    assert tc.post("/v1/model3d/shot", json={"glb_b64": "!!!not-b64!!!"}).status_code == 422
    assert tc.post("/v1/model3d/shot", json={"glb_b64": base64.b64encode(b"junk").decode()}).status_code == 422

    # Unavailable Chromium -> 503
    monkeypatch.setattr(
        model3d_api, "render_glb_shot", mock.Mock(side_effect=GraphicsRenderError("Chromium unavailable"))
    )
    r = tc.post("/v1/model3d/shot", json={"glb_b64": base64.b64encode(_sample_glb()).decode("ascii")})
    assert r.status_code == 503


# ---------- MCP tool tests ----------


def test_mcp_model3d_tools(tmp_path):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    api = mock.Mock()
    api.model3d_status.return_value = STATUS_PAYLOAD
    api.model3d_eval.return_value = EVAL_PAYLOAD
    api.model3d_shot.return_value = SHOT_PAYLOAD
    server = build_server(lambda: api)

    glb_file = tmp_path / "in.glb"
    glb_file.write_bytes(_sample_glb())
    out_mp4 = tmp_path / "out.mp4"
    out_dir = tmp_path / "artifacts"

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            st = await session.call_tool("model3d_status", {})
            ev = await session.call_tool(
                "model3d_eval",
                {"pipe_source": "flange = box(4,2,0.4)", "out_dir": str(out_dir)},
            )
            sh = await session.call_tool(
                "model3d_shot",
                {"glb_path": str(glb_file), "out_path": str(out_mp4), "move": "dolly", "seconds": 4.0},
            )
            return st, ev, sh

    st, ev, sh = anyio.run(go)
    assert not st.isError and json.loads(st.content[0].text)["sculta"]["available"] is True
    assert not ev.isError
    ev_json = json.loads(ev.content[0].text)
    assert set(ev_json["saved"]) == {"glb", "png", "svg"}
    assert (out_dir / "model.glb").is_file()
    assert not sh.isError
    assert out_mp4.is_file() and json.loads(sh.content[0].text)["frames"] == 180
