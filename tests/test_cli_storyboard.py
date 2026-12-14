"""Mocked-HTTP unit tests for every `video-studio storyboard` CLI subcommand."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

SB_ID = "11111111-1111-4111-8111-111111111111"
HASH = "a" * 64


def _sb_obj(*, approved: bool = False) -> dict:
    return {
        "id": SB_ID,
        "title": "Solis Mini Launch",
        "schema_version": "1",
        "status": "approved" if approved else "awaiting_approval",
        "revision": 1,
        "content_hash": HASH,
        "approved": approved,
        "approved_content_hash": HASH if approved else None,
        "approved_at": "2026-12-13T00:00:00Z" if approved else None,
        "approved_by": "tenant" if approved else None,
        "approval_notes": "ok" if approved else None,
        "latest_render_job_id": None,
        "storyboard": {
            "schema_version": "1",
            "title": "Solis Mini Launch",
            "canvas": [1080, 1920],
            "fps": 30,
            "target_duration_ms": 4000,
            "scenes": [{"scene_id": "SC-01", "start_ms": 0, "end_ms": 4000}],
        },
        "compiled_render_spec": None,
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
    }


def _install_mock(monkeypatch, handler):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    transport = httpx.MockTransport(handler)
    real_init = Client.__init__

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setattr(
        "video_studio.cli._client_for",
        lambda url, key: Client(
            ClientConfig(url, key),
            http=httpx.Client(
                base_url=url,
                headers={"Authorization": f"Bearer {key}"},
                transport=transport,
            ),
        ),
    )


def test_storyboard_cli_all_subcommands_json(monkeypatch, tmp_path: Path, capsys):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        p = req.url.path
        if p == "/v1/schemas/storyboard/1":
            return httpx.Response(
                200, json={"$schema": "https://json-schema.org/draft/2020-12/schema", "schema_version": "1"}
            )
        if p == "/v1/storyboards" and req.method == "POST":
            return httpx.Response(201, json=_sb_obj())
        if p == "/v1/storyboards" and req.method == "GET":
            return httpx.Response(200, json=[_sb_obj()])
        if p == "/v1/storyboards/draft":
            return httpx.Response(201, json=_sb_obj())
        if p == "/v1/storyboards/import":
            return httpx.Response(201, json=_sb_obj())
        if p == "/v1/storyboards/validate" or p.endswith("/validate"):
            return httpx.Response(200, json={"valid": True, "schema_version": "1", "errors": [], "warnings": []})
        if p.endswith("/approve"):
            return httpx.Response(200, json=_sb_obj(approved=True))
        if p.endswith("/compile"):
            return httpx.Response(
                200,
                json={
                    "storyboard_id": SB_ID,
                    "revision": 1,
                    "content_hash": HASH,
                    "render_spec": {"schema_version": "1", "tracks": []},
                    "render_spec_valid": True,
                    "warnings": [],
                },
            )
        if p.endswith("/render"):
            return httpx.Response(
                202,
                json={
                    "storyboard_id": SB_ID,
                    "revision": 1,
                    "content_hash": HASH,
                    "render_job": {"id": SB_ID, "status": "queued", "kind": "timeline_render"},
                },
            )
        if p.endswith("/export"):
            return httpx.Response(200, text="# Solis Mini Launch\n\n| Scene ID | Timecode |\n")
        if p == f"/v1/storyboards/{SB_ID}" and req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=_sb_obj())

    _install_mock(monkeypatch, handler)

    spec_file = tmp_path / "sb.json"
    spec_file.write_text(json.dumps({"schema_version": "1", "title": "Solis Mini"}), encoding="utf-8")
    md_file = tmp_path / "sb.md"
    md_file.write_text("| Scene ID | Timecode |\n| --- | --- |\n", encoding="utf-8")
    out_spec = tmp_path / "compiled.json"
    out_md = tmp_path / "exported.md"

    commands = [
        ["storyboard", "schema", "--json"],
        ["storyboard", "create", str(spec_file), "--json"],
        ["storyboard", "draft", "--title", "Solis Mini", "--brief", "Pocket solar lantern launch.", "--json"],
        ["storyboard", "import", str(md_file), "--json"],
        ["storyboard", "list", "--json"],
        ["storyboard", "show", SB_ID, "--json"],
        ["storyboard", "validate", SB_ID, "--json"],
        ["storyboard", "validate", "--file", str(spec_file), "--json"],
        ["storyboard", "approve", SB_ID, "--hash", HASH, "--yes", "--json"],
        ["storyboard", "compile", SB_ID, "-o", str(out_spec), "--json"],
        ["storyboard", "render", SB_ID, "--yes", "--json"],
        ["storyboard", "export", SB_ID, "-f", "md", "--json"],
        ["storyboard", "export", SB_ID, "-f", "md", "-o", str(out_md), "--json"],
        ["storyboard", "delete", SB_ID, "--yes", "--json"],
    ]

    for argv in commands:
        rc = cli.main(argv)
        out = capsys.readouterr()
        assert rc == 0, f"{argv} failed rc={rc} err={out.err!r}"
        parsed = json.loads(out.out)
        assert isinstance(parsed, (dict, list))

    assert out_spec.is_file()
    assert out_md.is_file()
    assert ("POST", "/v1/storyboards") in seen
    assert ("POST", f"/v1/storyboards/{SB_ID}/approve") in seen
    assert ("POST", f"/v1/storyboards/{SB_ID}/compile") in seen
    assert ("POST", f"/v1/storyboards/{SB_ID}/render") in seen


def test_storyboard_cli_validate_returns_exit_7_when_invalid(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "valid": False,
                "schema_version": "1",
                "errors": [
                    {
                        "pointer": "/scenes/0/transition_out/type",
                        "code": "unsupported_transition",
                        "message": "unsupported transition 'spin'; nearest supported option is 'whip_pan'",
                    }
                ],
                "warnings": [],
            },
        )

    _install_mock(monkeypatch, handler)
    rc = cli.main(["storyboard", "validate", SB_ID, "--json"])
    out = capsys.readouterr()
    assert rc == 7
    doc = json.loads(out.out)
    assert doc["valid"] is False
    assert doc["errors"][0]["pointer"] == "/scenes/0/transition_out/type"


def test_storyboard_cli_error_returns_nonzero_and_whop_help(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "storyboard not found"})

    _install_mock(monkeypatch, handler)
    rc = cli.main(["storyboard", "show", SB_ID, "--json"])
    out = capsys.readouterr()
    assert rc == 4
    assert out.out == ""
    err_lines = [line for line in out.err.splitlines() if line.strip()]
    err_doc = json.loads(err_lines[-1])
    assert err_doc["status"] == 404

    with pytest.raises(SystemExit) as exc:
        cli.main(["storyboard", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio storyboard" in help_out
    assert "compile" in help_out
    assert "import" in help_out
