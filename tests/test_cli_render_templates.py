"""CLI, HTTP Client, and MCP tool tests for `video-studio render-templates` and `renders init --with-fx`."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import httpx
from rich.console import Console

from video_studio import cli, mcp_server
from video_studio.client import Client, ClientConfig
from video_studio.render_spec import validate_spec_payload

TPL_ID = str(uuid.UUID("11111111-1111-4111-8111-111111111111"))
JOB_ID = str(uuid.UUID("22222222-2222-4222-8222-222222222222"))
BATCH_ID = str(uuid.UUID("33333333-3333-4333-8333-333333333333"))


def _tpl_payload(version: int = 1) -> dict:
    return {
        "id": TPL_ID,
        "name": "Promo Short",
        "description": "Vertical 9:16 template",
        "spec_template": {"schema_version": "2", "name": "{{headline}}", "tracks": []},
        "variables": [
            {"name": "headline", "type": "string", "required": True, "default": None, "description": "Title"},
            {"name": "duration_ms", "type": "integer", "required": False, "default": 2000, "description": None},
        ],
        "version": version,
        "created_at": "2026-12-12T00:00:00Z",
        "updated_at": "2026-12-12T00:00:00Z",
    }


def _job_payload(status_val: str = "queued") -> dict:
    return {
        "id": JOB_ID,
        "kind": "timeline_render",
        "schema_version": "2",
        "name": "Launch Day",
        "status": status_val,
        "stage": None,
        "progress": 1.0 if status_val == "succeeded" else 0.0,
        "detail": "done" if status_val == "succeeded" else None,
        "attempts": 1,
        "error": None,
        "result": {"file": "output.mp4", "duration_ms": 2000, "sha256": "a" * 64}
        if status_val == "succeeded"
        else None,
        "output": {"width": 1080, "height": 1920, "fps": 30, "format": "mp4"},
        "files": {"output.mp4": "http://api.test/v1/media/tok"} if status_val == "succeeded" else None,
        "created_at": "2026-12-12T00:00:00Z",
        "started_at": None,
        "finished_at": None,
    }


def _mock_client(handler) -> Client:
    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    return Client(ClientConfig("http://api.test", "test-key"), http=http)


def _run_cli(monkeypatch, capsys, client: Client, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: Console(no_color=True, width=120))
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_renders_init_with_fx_produces_valid_v2_spec(tmp_path: Path, monkeypatch, capsys):
    out_file = tmp_path / "fx.json"
    rc, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        _mock_client(lambda _req: httpx.Response(500)),
        ["renders", "init", "--preset", "vertical", "--with-fx", "-o", str(out_file), "--json"],
    )
    assert rc == 0, stderr
    data = json.loads(stdout)
    assert data["spec"]["schema_version"] == "2"
    spec, res = validate_spec_payload(data["spec"])
    assert spec is not None and res.valid is True
    assert any(t["kind"] == "shape" for t in data["spec"]["tracks"])


def test_cli_render_templates_all_subcommands_json_and_human(tmp_path: Path, monkeypatch, capsys):
    seen: list[tuple[str, str, dict | None, dict]] = []
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42fake"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, body, dict(request.headers)))
        method, path = request.method, request.url.path
        if method == "GET" and path == "/v1/render-templates":
            return httpx.Response(200, json=[_tpl_payload()])
        if method == "POST" and path == "/v1/render-templates":
            return httpx.Response(201, json=_tpl_payload())
        if method == "GET" and path == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(200, json=_tpl_payload())
        if method == "PATCH" and path == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(200, json=_tpl_payload(version=2))
        if method == "DELETE" and path == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(204)
        if method == "POST" and path == f"/v1/render-templates/{TPL_ID}/preview":
            return httpx.Response(
                200,
                json={
                    "template_id": TPL_ID,
                    "template_version": 1,
                    "spec": {"name": "Hi"},
                    "validation": {"valid": True, "errors": []},
                },
            )
        if method == "POST" and path == f"/v1/render-templates/{TPL_ID}/render":
            assert request.headers.get("idempotency-key") == "rk-1"
            assert body == {"variables": {"headline": "Launch", "duration_ms": 2500}}
            return httpx.Response(202, json=_job_payload("queued"))
        if method == "GET" and path == f"/v1/renders/{JOB_ID}":
            return httpx.Response(200, json=_job_payload("succeeded"))
        if method == "GET" and path == "/v1/media/tok":
            return httpx.Response(200, content=mp4_bytes)
        if method == "POST" and path == f"/v1/render-templates/{TPL_ID}/batch":
            assert request.headers.get("idempotency-key") == "bk-1"
            return httpx.Response(
                202,
                json={
                    "id": BATCH_ID,
                    "template_id": TPL_ID,
                    "template_version": 1,
                    "name": "CSV Batch",
                    "row_count": 2,
                    "queued_count": 2,
                    "rejected_count": 0,
                    "rows": [
                        {"row": 1, "status": "queued", "job_id": JOB_ID, "error": None, "job": None},
                        {"row": 2, "status": "queued", "job_id": JOB_ID, "error": None, "job": None},
                    ],
                    "created_at": "2026-12-12T00:00:00Z",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = _mock_client(handler)

    def fake_download(url: str, dest: Path) -> Path:
        assert url == "http://api.test/v1/media/tok"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(mp4_bytes)
        return dest

    monkeypatch.setattr(client, "download", fake_download)

    spec_file = tmp_path / "bp.json"
    spec_file.write_text(json.dumps({"schema_version": "2", "name": "{{headline}}", "tracks": []}), encoding="utf-8")
    vars_file = tmp_path / "vars.json"
    vars_file.write_text(json.dumps([{"name": "headline", "type": "string", "required": True}]), encoding="utf-8")
    csv_file = tmp_path / "rows.csv"
    csv_file.write_text("headline,duration_ms\nA,2000\nB,3000\n", encoding="utf-8")
    dl_file = tmp_path / "out.mp4"

    # list (--json + table)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["render-templates", "list", "--json"])
    assert rc == 0 and "error:" not in err and json.loads(out)[0]["id"] == TPL_ID
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["render-templates", "list"])
    assert rc == 0 and "Promo Short" in out

    # create (--json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "render-templates",
            "create",
            str(spec_file),
            "--name",
            "Promo Short",
            "--vars-file",
            str(vars_file),
            "--json",
        ],
    )
    assert rc == 0 and "error:" not in err and json.loads(out)["id"] == TPL_ID

    # show (--json + human)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["render-templates", "show", TPL_ID, "--json"])
    assert rc == 0 and "error:" not in err and json.loads(out)["version"] == 1
    rc, out, _ = _run_cli(monkeypatch, capsys, client, ["render-templates", "show", TPL_ID])
    assert rc == 0 and "headline" in out

    # update (--json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["render-templates", "update", TPL_ID, "--description", "New desc", "--json"],
    )
    assert rc == 0 and "error:" not in err and json.loads(out)["version"] == 2

    # preview (--json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["render-templates", "preview", TPL_ID, "--var", "headline=Launch", "--json"],
    )
    assert rc == 0 and "error:" not in err and json.loads(out)["validation"]["valid"] is True

    # render (--var typed int, --idempotency-key, --wait, --download, --json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "render-templates",
            "render",
            TPL_ID,
            "--var",
            "headline=Launch",
            "--var",
            "duration_ms=2500",
            "--idempotency-key",
            "rk-1",
            "--wait",
            "--download",
            str(dl_file),
            "--json",
        ],
    )
    assert rc == 0, err
    ren_json = json.loads(out)
    assert ren_json["id"] == JOB_ID
    assert ren_json["downloaded_path"] == str(dl_file)
    assert dl_file.read_bytes() == mp4_bytes

    # batch (CSV auto-detected, --idempotency-key, --json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "render-templates",
            "batch",
            TPL_ID,
            str(csv_file),
            "--name",
            "CSV Batch",
            "--idempotency-key",
            "bk-1",
            "--json",
        ],
    )
    assert rc == 0 and "error:" not in err and json.loads(out)["id"] == BATCH_ID

    # delete (--yes --json, no interactive prompt)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["render-templates", "delete", TPL_ID, "--yes", "--json"])
    assert rc == 0 and "error:" not in err and json.loads(out) == {"deleted": True, "id": TPL_ID}


def test_cli_render_templates_returns_nonzero_on_api_error(monkeypatch, capsys):
    client = _mock_client(lambda _req: httpx.Response(404, json={"detail": "render template not found"}))
    rc, _out, err = _run_cli(monkeypatch, capsys, client, ["render-templates", "show", TPL_ID, "--json"])
    assert rc != 0
    assert "404" in err or "not found" in err


def test_mcp_render_template_and_get_render_tools(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        m, p = request.method, request.url.path
        if m == "GET" and p == f"/v1/renders/{JOB_ID}":
            return httpx.Response(200, json=_job_payload("succeeded"))
        if m == "GET" and p == "/v1/render-templates":
            return httpx.Response(200, json=[_tpl_payload()])
        if m == "POST" and p == "/v1/render-templates":
            return httpx.Response(201, json=_tpl_payload())
        if m == "GET" and p == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(200, json=_tpl_payload())
        if m == "PATCH" and p == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(200, json=_tpl_payload(version=2))
        if m == "DELETE" and p == f"/v1/render-templates/{TPL_ID}":
            return httpx.Response(204)
        if m == "POST" and p == f"/v1/render-templates/{TPL_ID}/preview":
            return httpx.Response(
                200, json={"template_id": TPL_ID, "template_version": 1, "spec": {}, "validation": {"valid": True}}
            )
        if m == "POST" and p == f"/v1/render-templates/{TPL_ID}/render":
            return httpx.Response(202, json=_job_payload("queued"))
        if m == "POST" and p == f"/v1/render-templates/{TPL_ID}/batch":
            return httpx.Response(202, json={"id": BATCH_ID, "queued_count": 1, "rejected_count": 0, "rows": []})
        return httpx.Response(404, json={"detail": "not found"})

    client = _mock_client(handler)
    server = mcp_server.build_server(client_factory=lambda: client)

    async def _run():
        tools = {t.name for t in await server.list_tools()}
        expected = {
            "get_render",
            "list_render_templates",
            "create_render_template",
            "get_render_template",
            "update_render_template",
            "delete_render_template",
            "preview_render_template",
            "render_from_template",
            "batch_render_from_template",
        }
        assert expected <= tools

        for name, args in (
            ("get_render", {"render_id": JOB_ID}),
            ("list_render_templates", {}),
            ("create_render_template", {"name": "Promo Short", "spec_template": {"schema_version": "2", "tracks": []}}),
            ("get_render_template", {"template_id": TPL_ID}),
            ("update_render_template", {"template_id": TPL_ID, "description": "v2"}),
            ("preview_render_template", {"template_id": TPL_ID, "variables": {"headline": "X"}}),
            ("render_from_template", {"template_id": TPL_ID, "variables": {"headline": "X"}, "idempotency_key": "k1"}),
            (
                "batch_render_from_template",
                {"template_id": TPL_ID, "rows": [{"headline": "X"}], "idempotency_key": "b1"},
            ),
            ("delete_render_template", {"template_id": TPL_ID}),
        ):
            res = await server.call_tool(name, args)
            assert res
            content = res[0] if isinstance(res, tuple) else res
            assert content and json.loads(content[0].text) is not None

    asyncio.run(_run())
