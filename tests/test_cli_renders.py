"""Unit, MCP, and real in-process integration tests for `video-studio renders`."""

from __future__ import annotations

import builtins
import io
import json
import math
import struct
import subprocess
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.test_cli_more import _out, console, use_client  # noqa: F401  (pytest fixtures)
from tests.test_render_spec_api import _FakeDB, _make_job_obj, _make_tenant_obj
from video_studio import cli
from video_studio import client as client_mod
from video_studio.cli_renders import EXIT_INVALID_SPEC, build_starter_spec
from video_studio.client import Client, ClientConfig
from video_studio.config import get_settings
from video_studio.db import JobStatus, get_session
from video_studio.render import _ffmpeg, probe
from video_studio.render_spec import RenderSpec
from video_studio.render_spec_job import render_spec_sync
from video_studio.storage import job_dir
from video_studio.usage import TIMELINE_RENDER_KIND


def _mock_http_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


# ------------------------------------------------------------------ init


@pytest.mark.parametrize(
    ("preset", "expected_size"),
    [
        ("vertical", (1080, 1920)),
        ("landscape", (1920, 1080)),
        ("square", (1080, 1080)),
    ],
)
def test_renders_init_writes_valid_starter_presets(preset, expected_size, tmp_path, console):  # noqa: F811
    out_file = tmp_path / f"{preset}.json"
    assert cli.main(["renders", "init", "--preset", preset, "-o", str(out_file)]) == 0
    assert out_file.is_file()
    spec_dict = json.loads(out_file.read_text(encoding="utf-8"))
    parsed = RenderSpec.model_validate(spec_dict)
    assert (parsed.output.width, parsed.output.height) == expected_size
    assert parsed.schema_version == "1"
    assert parsed.effective_duration_ms() == 3000
    assert f"{expected_size[0]}x{expected_size[1]}" in _out(console)


def test_renders_init_json_and_overwrite_protection(tmp_path, capsys):
    out_file = tmp_path / "starter.json"
    assert cli.main(["renders", "init", "--preset", "vertical", "-o", str(out_file), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["preset"] == "vertical"
    assert doc["path"] == str(out_file)
    assert doc["spec"]["output"]["width"] == 1080

    # Existing file is protected without --force/--yes (never prompts).
    assert cli.main(["renders", "init", "-o", str(out_file)]) == 1
    assert "already exists" in capsys.readouterr().err

    # --yes overwrites without prompting.
    assert cli.main(["renders", "init", "--preset", "square", "-o", str(out_file), "--yes", "--json"]) == 0
    doc2 = json.loads(capsys.readouterr().out)
    assert doc2["spec"]["output"]["width"] == 1080
    assert doc2["spec"]["output"]["height"] == 1080

    # Omitting -o prints the starter spec JSON to stdout.
    assert cli.main(["renders", "init", "--preset", "landscape", "--json"]) == 0
    raw = json.loads(capsys.readouterr().out)
    assert (raw["output"]["width"], raw["output"]["height"]) == (1920, 1080)

    # Invalid duration fails cleanly.
    assert cli.main(["renders", "init", "--duration-ms", "50"]) == 1
    assert "duration_ms" in capsys.readouterr().err


# ------------------------------------------------------------------ schema


def test_renders_schema_stdout_and_file(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    seen = []
    schema_payload = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "schema_version": "1",
        "type": "object",
        "properties": {"schema_version": {"const": "1"}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json=schema_payload)

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)
        assert cli.main(["renders", "schema", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == schema_payload

        dest = tmp_path / "schema.json"
        assert cli.main(["renders", "schema", "-o", str(dest)]) == 0
        assert json.loads(dest.read_text(encoding="utf-8")) == schema_payload
        assert str(dest) in _out(console)
        capsys.readouterr()

        dest2 = tmp_path / "schema2.json"
        assert cli.main(["renders", "schema", "-o", str(dest2), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["path"] == str(dest2) and out["schema_version"] == "1"

    assert seen == [
        ("GET", "/v1/schemas/render-spec/1"),
        ("GET", "/v1/schemas/render-spec/1"),
        ("GET", "/v1/schemas/render-spec/1"),
    ]


# ------------------------------------------------------------------ validate


def test_renders_validate_valid_and_invalid_exit_7(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(build_starter_spec("vertical")), encoding="utf-8")

    valid_resp = {
        "valid": True,
        "schema_version": "1",
        "errors": [],
        "warnings": ["solid color preview"],
        "summary": {
            "duration_ms": 3000,
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "format": "mp4",
            "frame_count": 90,
            "track_count": 4,
            "clip_count": 6,
            "transition_count": 1,
        },
    }
    invalid_resp = {
        "valid": False,
        "schema_version": "1",
        "errors": [
            {"pointer": "/output/width", "code": "value_error", "message": "width must be even"},
            {"pointer": "/tracks/0/clips/0/start_ms", "code": "greater_than_equal", "message": "must be >= 0"},
        ],
        "warnings": [],
        "summary": None,
    }
    mode = {"resp": valid_resp}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/renders/validate"
        return httpx.Response(200, json=mode["resp"])

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # Valid (human + --json)
        assert cli.main(["renders", "validate", str(spec_path)]) == 0
        human = _out(console)
        assert "VALID" in human and "1080x1920" in human and "solid color preview" in human
        capsys.readouterr()

        assert cli.main(["renders", "validate", str(spec_path), "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == valid_resp

        # Invalid -> prints JSON pointers, exits 7
        mode["resp"] = invalid_resp
        assert cli.main(["renders", "validate", str(spec_path)]) == EXIT_INVALID_SPEC == 7
        err_table = _out(console)
        assert "/output/width" in err_table
        assert "/tracks/0/clips/0/start_ms" in err_table
        assert "width must be even" in err_table
        capsys.readouterr()

        # Invalid with --json -> still prints one JSON doc to stdout and exits 7
        assert cli.main(["renders", "validate", str(spec_path), "--json"]) == 7
        assert json.loads(capsys.readouterr().out) == invalid_resp

        # Stdin support ('-')
        mode["resp"] = valid_resp
        monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(spec_path.read_bytes())))
        assert cli.main(["renders", "validate", "-", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["valid"] is True

        # Missing file / bad JSON -> exit 1
        assert cli.main(["renders", "validate", str(tmp_path / "missing.json")]) == 1
        assert "not found" in capsys.readouterr().err

        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        assert cli.main(["renders", "validate", str(bad_json)]) == 1
        assert "invalid JSON" in capsys.readouterr().err


# ------------------------------------------------------------------ estimate


def test_renders_estimate_human_and_json(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(build_starter_spec("vertical")), encoding="utf-8")
    est_resp = {
        "schema_version": "1",
        "duration_ms": 3000,
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "format": "mp4",
        "frame_count": 90,
        "quota_duration_ms": 3000,
        "quota": {
            "plan": "pro",
            "duration_ms": 3000,
            "quota_duration_ms": 3000,
            "quota_seconds": 3,
            "monthly_render_seconds": 3600,
            "render_seconds_used": 120,
            "render_seconds_remaining": 3480,
            "max_video_seconds": 180,
            "fits_quota": True,
            "fits_max_video_seconds": True,
        },
        "provider_cost_usd": 0.003,
        "provider_cost_reason": None,
        "provider_cost_breakdown": [
            {
                "pointer": "/tracks/0/clips/0/provider",
                "provider": "replicate",
                "kind": "image",
                "unit": "image",
                "quantity": 1.0,
                "unit_price_usd": 0.003,
                "cost_usd": 0.003,
                "reason": None,
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/renders/estimate"
        return httpx.Response(200, json=est_resp)

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)
        assert cli.main(["renders", "estimate", str(spec_path)]) == 0
        out = _out(console)
        assert "3.00s" in out and "1080x1920" in out and "$0.0030" in out and "replicate" in out
        capsys.readouterr()

        assert cli.main(["renders", "estimate", str(spec_path), "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == est_resp


# ------------------------------------------------------------------ create / show / frame


def test_renders_create_wait_download_show_and_frame(tmp_path, monkeypatch, capsys, console):  # noqa: F811
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(build_starter_spec("vertical")), encoding="utf-8")

    render_id = str(uuid.uuid4())
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-bytes"
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42fake-mp4"
    polls = {"n": 0}
    seen_requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path, dict(request.headers)))
        if request.method == "POST" and request.url.path == "/v1/renders":
            return httpx.Response(
                202,
                json={
                    "id": render_id,
                    "kind": TIMELINE_RENDER_KIND,
                    "schema_version": "1",
                    "name": "Starter vertical render",
                    "status": "queued",
                    "stage": None,
                    "progress": 0.0,
                    "detail": None,
                    "attempts": 0,
                    "error": None,
                    "result": None,
                    "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
                    "files": None,
                    "created_at": "2026-12-10T12:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/renders/{render_id}":
            polls["n"] += 1
            if polls["n"] == 1 and "wait_s" in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "id": render_id,
                        "kind": TIMELINE_RENDER_KIND,
                        "schema_version": "1",
                        "name": "Starter vertical render",
                        "status": "running",
                        "stage": "render",
                        "progress": 0.5,
                        "detail": "encoding",
                        "attempts": 1,
                        "error": None,
                        "result": None,
                        "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
                        "files": None,
                        "created_at": "2026-12-10T12:00:00Z",
                        "started_at": "2026-12-10T12:00:01Z",
                        "finished_at": None,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": render_id,
                    "kind": TIMELINE_RENDER_KIND,
                    "schema_version": "1",
                    "name": "Starter vertical render",
                    "status": "succeeded",
                    "stage": "render",
                    "progress": 1.0,
                    "detail": "done",
                    "attempts": 1,
                    "error": None,
                    "result": {"file": "output.mp4", "duration_ms": 3000, "sha256": "ab" * 32},
                    "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
                    "files": {"output.mp4": f"http://api.test/v1/media/tok-{render_id}"},
                    "created_at": "2026-12-10T12:00:00Z",
                    "started_at": "2026-12-10T12:00:01Z",
                    "finished_at": "2026-12-10T12:00:04Z",
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/renders/{render_id}/frame":
            assert request.url.params.get("t") == "1.5"
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)

    def fake_download(url: str, dest: Path) -> Path:
        assert url == f"http://api.test/v1/media/tok-{render_id}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(mp4_bytes)
        return dest

    monkeypatch.setattr(c, "download", fake_download)

    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # 1. create without --wait
        assert cli.main(["renders", "create", str(spec_path), "--idempotency-key", "idem-1", "--json"]) == 0
        created = json.loads(capsys.readouterr().out)
        assert created["id"] == render_id and created["status"] == "queued"
        assert seen_requests[-1][2].get("idempotency-key") == "idem-1"

        # 2. create --wait --download PATH --json
        dl_file = tmp_path / "downloaded.mp4"
        assert cli.main(["renders", "create", str(spec_path), "--wait", "--download", str(dl_file), "--json"]) == 0
        done = json.loads(capsys.readouterr().out)
        assert done["status"] == "succeeded"
        assert done["downloaded_path"] == str(dl_file)
        assert dl_file.read_bytes() == mp4_bytes

        # 3. show (human + --json)
        assert cli.main(["renders", "show", render_id]) == 0
        shown = _out(console)
        assert render_id in shown and "succeeded" in shown and "output.mp4" in shown
        capsys.readouterr()

        assert cli.main(["renders", "show", render_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == render_id

        # 4. frame --t 1.5 -o preview.png (human + --json)
        frame_file = tmp_path / "preview.png"
        assert cli.main(["renders", "frame", render_id, "--t", "1.5", "-o", str(frame_file)]) == 0
        assert frame_file.read_bytes() == png_bytes
        assert str(frame_file) in _out(console)
        capsys.readouterr()

        frame_file2 = tmp_path / "preview2.png"
        assert cli.main(["renders", "frame", render_id, "--t", "1.5", "-o", str(frame_file2), "--json"]) == 0
        fdoc = json.loads(capsys.readouterr().out)
        assert fdoc == {"render_id": render_id, "t": 1.5, "path": str(frame_file2), "bytes": len(png_bytes)}

        # Negative --t fails cleanly
        assert cli.main(["renders", "frame", render_id, "--t", "-0.5", "-o", str(frame_file2)]) == 1
        assert "--t must be >= 0" in capsys.readouterr().err


def test_renders_create_wait_failed_exits_nonzero(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(build_starter_spec("vertical")), encoding="utf-8")
    rid = str(uuid.uuid4())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"id": rid, "status": "queued"})
        return httpx.Response(200, json={"id": rid, "status": "failed", "error": "codec error"})

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)
        assert cli.main(["renders", "create", str(spec_path), "--wait", "--json"]) == 1
        captured = capsys.readouterr()
        assert json.loads(captured.out)["status"] == "failed"
        assert "codec error" in captured.err


def test_renders_cli_does_not_import_server_modules(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(build_starter_spec("vertical")), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/schemas/render-spec/1":
            return httpx.Response(200, json={"schema_version": "1"})
        if request.url.path == "/v1/renders/validate":
            return httpx.Response(200, json={"valid": True, "errors": [], "warnings": []})
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)
    original_import = builtins.__import__

    def guard(name, *args, **kwargs):
        assert name not in {"video_studio.api", "video_studio.render_spec_api", "video_studio.render_spec_job"}
        return original_import(name, *args, **kwargs)

    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)
        monkeypatch.setattr(builtins, "__import__", guard)
        assert cli.main(["renders", "schema", "--json"]) == 0
        assert cli.main(["renders", "validate", str(spec_path), "--json"]) == 0
        capsys.readouterr()


# ------------------------------------------------------------------ MCP render-spec tools


def test_mcp_render_spec_tools_validate_estimate_and_create(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import anyio
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("idempotency-key")))
        if request.url.path == "/v1/renders/validate":
            return httpx.Response(200, json={"valid": True, "schema_version": "1", "errors": []})
        if request.url.path == "/v1/renders/estimate":
            return httpx.Response(200, json={"duration_ms": 3000, "provider_cost_usd": 0.0})
        if request.url.path == "/v1/renders":
            return httpx.Response(202, json={"id": "r-mcp-1", "status": "queued"})
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)
    spec = build_starter_spec("vertical")

    async def run_calls():
        server = build_server(lambda: c)
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            r_val = await session.call_tool("validate_render_spec", {"spec": spec})
            r_est = await session.call_tool("estimate_render_spec", {"spec": spec})
            r_crt = await session.call_tool("create_render", {"spec": spec, "idempotency_key": "mcp-r1"})
            return r_val, r_est, r_crt

    with http:
        r_val, r_est, r_crt = anyio.run(run_calls)

    assert not r_val.isError and json.loads(r_val.content[0].text)["valid"] is True
    assert not r_est.isError and json.loads(r_est.content[0].text)["duration_ms"] == 3000
    assert not r_crt.isError and json.loads(r_crt.content[0].text)["id"] == "r-mcp-1"
    assert seen == [
        ("POST", "/v1/renders/validate", None),
        ("POST", "/v1/renders/estimate", None),
        ("POST", "/v1/renders", "mcp-r1"),
    ]


# ------------------------------------------------------------------ Real in-process integration test + ffprobe


def _audio_rms(mp4_path: Path) -> float:
    raw = subprocess.check_output(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-i",
            str(mp4_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "44100",
            "-f",
            "s16le",
            "pipe:1",
        ],
        timeout=30,
    )
    assert len(raw) >= 2
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


@pytest.mark.render
def test_integration_init_validate_create_wait_download_frame_and_ffprobe(tmp_path, monkeypatch, capsys):
    """End-to-end CLI flow against the real FastAPI app in-process with real FFmpeg render + ffprobe check."""
    from video_studio import render_spec_api
    from video_studio.api import JobOut, app, current_tenant
    from video_studio.quotas import Usage

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("VS_SIGNING_SECRET", "s" * 32)
    monkeypatch.setenv("VS_PUBLIC_BASE_URL", "http://testserver")
    get_settings.cache_clear()

    owner = _make_tenant_obj("pro")
    db = _FakeDB(tenants={owner.id: owner})
    worker_threads: list[threading.Thread] = []

    app.dependency_overrides[current_tenant] = lambda: owner.id
    app.dependency_overrides[get_session] = lambda: db
    monkeypatch.setattr("video_studio.render_spec.current_usage", lambda _db, _tid, _now, **_kw: Usage(0.0, 0))

    def fake_queue(_db, tenant_id, kind, topic, options, idempotency_key, *, reserved_render_ms=None):
        job = _make_job_obj(tenant_id, options["spec"], job_status=JobStatus.QUEUED, idempotency_key=idempotency_key)
        db.jobs.append(job)

        def _render_bg():
            job.status = JobStatus.RUNNING
            job.stage = "render"
            job.started_at = datetime.now(UTC)
            spec_obj = RenderSpec.model_validate(options["spec"])
            jdir = job_dir(get_settings().data_dir, tenant_id, job.id)
            out_mp4 = jdir / "output.mp4"
            summary = render_spec_sync(spec_obj, out_mp4, tmp_path / "work" / str(job.id), timeout_s=120)
            job.result = {
                "file": "output.mp4",
                "duration_ms": summary["duration_ms"],
                "sha256": summary["sha256"],
                "size_bytes": out_mp4.stat().st_size,
            }
            job.progress = 1.0
            job.detail = "done"
            job.finished_at = datetime.now(UTC)
            job.status = JobStatus.SUCCEEDED

        t = threading.Thread(target=_render_bg, daemon=True)
        worker_threads.append(t)
        t.start()
        return JobOut.model_validate(job, from_attributes=True)

    monkeypatch.setattr(render_spec_api, "queue", fake_queue)

    try:
        with TestClient(app) as tc:
            # Bridge Client.download's unsigned httpx.stream() to the in-process TestClient.
            @contextmanager
            def _inprocess_stream(method: str, url: str, **kwargs):
                resp = tc.request(method, url)
                yield resp

            monkeypatch.setattr(client_mod.httpx, "stream", _inprocess_stream)
            monkeypatch.setattr(cli, "_client", lambda: Client(ClientConfig("http://testserver", "vs_test"), http=tc))

            # 1. renders init -> starter vertical 9:16 spec
            spec_file = tmp_path / "starter.json"
            assert cli.main(["renders", "init", "--preset", "vertical", "-o", str(spec_file), "--json"]) == 0
            init_doc = json.loads(capsys.readouterr().out)
            assert init_doc["preset"] == "vertical"

            # 2. renders schema -> live GET /v1/schemas/render-spec/1
            assert cli.main(["renders", "schema", "--json"]) == 0
            assert json.loads(capsys.readouterr().out)["schema_version"] == "1"

            # 3. renders validate -> live POST /v1/renders/validate
            assert cli.main(["renders", "validate", str(spec_file), "--json"]) == 0
            val_doc = json.loads(capsys.readouterr().out)
            assert val_doc["valid"] is True
            assert val_doc["summary"]["duration_ms"] == 3000

            # 4. renders estimate -> live POST /v1/renders/estimate
            assert cli.main(["renders", "estimate", str(spec_file), "--json"]) == 0
            est_doc = json.loads(capsys.readouterr().out)
            assert est_doc["duration_ms"] == 3000 and est_doc["quota"]["fits_quota"] is True

            # 5. renders create --wait --download -> real FFmpeg render + signed download
            out_mp4 = tmp_path / "final.mp4"
            assert (
                cli.main(
                    [
                        "renders",
                        "create",
                        str(spec_file),
                        "--idempotency-key",
                        "cli-e2e-1",
                        "--wait",
                        "--download",
                        str(out_mp4),
                        "--json",
                    ]
                )
                == 0
            )
            created = json.loads(capsys.readouterr().out)
            assert created["status"] == "succeeded"
            assert created["downloaded_path"] == str(out_mp4)
            assert out_mp4.is_file() and out_mp4.stat().st_size > 1000

            # 6. ffprobe the downloaded MP4 (9:16 1080x1920, H.264, AAC stereo 44.1kHz, ~3.0s, audible audio)
            info = probe(out_mp4)
            v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
            a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
            assert len(v_streams) == 1
            assert len(a_streams) == 1
            assert (v_streams[0]["width"], v_streams[0]["height"]) == (1080, 1920)
            assert v_streams[0]["codec_name"] == "h264"
            assert v_streams[0]["pix_fmt"] == "yuv420p"
            assert a_streams[0]["codec_name"] == "aac"
            assert int(a_streams[0]["sample_rate"]) == 44100
            assert int(a_streams[0]["channels"]) == 2
            duration_s = float(info["format"]["duration"])
            assert abs(duration_s - 3.0) <= 0.2, f"expected ~3.0s, got {duration_s}s"
            assert _audio_rms(out_mp4) > 0.005, "expected audible audio stream"

            # 7. renders show + renders frame against the finished render
            render_id = created["id"]
            assert cli.main(["renders", "show", render_id, "--json"]) == 0
            assert json.loads(capsys.readouterr().out)["id"] == render_id

            frame_png = tmp_path / "frame_1s.png"
            assert cli.main(["renders", "frame", render_id, "--t", "1.0", "-o", str(frame_png), "--json"]) == 0
            frame_doc = json.loads(capsys.readouterr().out)
            assert frame_doc["bytes"] > 1000
            with Image.open(frame_png) as im:
                assert im.size == (1080, 1920)
    finally:
        for t in worker_threads:
            t.join(timeout=10)
        app.dependency_overrides.pop(current_tenant, None)
        app.dependency_overrides.pop(get_session, None)
        get_settings.cache_clear()
