"""CLI & MCP tests for `video-studio media` (VS-08-006).

Verifies every command (`list`, `upload`, `show`, `download`, `delete`, `render`) against a mocked
HTTP `Client` (no DB shortcuts), `--json` single-document stdout purity, `--yes`/non-TTY
non-prompting behavior, semantic non-zero exit codes, Whop-style `--help`, and MCP tool wiring.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _sample_item(media_id: str, tenant_id: str, category: str = "image", filename: str = "hero.png") -> dict:
    return {
        "media_id": media_id,
        "tenant_id": tenant_id,
        "category": category,
        "filename": filename,
        "object_key": f"tenants/{tenant_id}/media/{media_id}/source",
        "content_type": "image/png" if category in ("image", "logo") else "audio/wav",
        "canonical_ext": ".png" if category in ("image", "logo") else ".wav",
        "container": "png" if category in ("image", "logo") else "wav",
        "size_bytes": 1234,
        "sha256": "a" * 64,
        "width": 1080 if category in ("image", "logo") else None,
        "height": 1920 if category in ("image", "logo") else None,
        "duration_ms": 5000 if category == "music" else None,
        "has_alpha": category == "logo",
        "video_codec": None,
        "audio_codec": "pcm_s16le" if category == "music" else None,
        "sample_rate": 44100 if category == "music" else None,
        "channels": 2 if category == "music" else None,
        "tags": ["brand", "hero"],
        "attestation": {
            "rights_attested": True,
            "attested_by": "Jane Doe",
            "attested_at": "2026-12-13T00:00:00+00:00",
            "license_basis": "customer-owned",
            "attribution": "Studio Team",
        },
        "provenance": {
            "source": "tenant-media-library",
            "license": "customer-owned;attested_by=Jane Doe;attested_at=2026-12-13T00:00:00+00:00",
            "author": "Studio Team",
            "upload_id": media_id,
        },
        "created_at": "2026-12-13T00:00:00+00:00",
    }


def test_media_cli_crud_and_render(monkeypatch, capsys, console, tmp_path: Path):  # noqa: F811
    tid = str(uuid.uuid4())
    mid = str(uuid.uuid4())
    music_id = str(uuid.uuid4())
    logo_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    item = _sample_item(mid, tid)
    raw_bytes = b"\x89PNG\r\n\x1a\nFAKEPNG"
    seen: list[tuple[str, str]] = []
    job_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/media":
            return httpx.Response(200, json=[item])
        if request.method == "POST" and request.url.path == "/v1/media":
            body_text = request.content.decode("latin1")
            assert 'name="rights_attested"' in body_text
            assert 'name="category"' in body_text
            return httpx.Response(201, json=item)
        if request.method == "GET" and request.url.path == f"/v1/media/items/{mid}":
            return httpx.Response(200, json=item)
        if request.method == "GET" and request.url.path == f"/v1/media/items/{mid}/content":
            return httpx.Response(200, content=raw_bytes, headers={"Content-Type": "image/png"})
        if request.method == "DELETE" and request.url.path == f"/v1/media/items/{mid}":
            return httpx.Response(200, json={"deleted": True, "media_id": mid})
        if request.method == "POST" and request.url.path == "/v1/jobs":
            job_bodies.append(json.loads(request.content.decode()))
            return httpx.Response(
                202,
                json={"id": job_id, "topic": "Ocean Tides", "template": "bold", "status": "queued"},
            )
        return httpx.Response(404, json={"detail": "media item not found"})

    src_file = tmp_path / "hero.png"
    src_file.write_bytes(raw_bytes)
    dl_file = tmp_path / "downloaded.png"

    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # list (human + --json)
        assert cli.main(["media", "list"]) == 0
        assert "hero.png" in _out(console)
        capsys.readouterr()

        assert cli.main(["media", "list", "--category", "image", "--tag", "hero", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [item]

        # upload (--json)
        assert (
            cli.main(
                [
                    "media",
                    "upload",
                    str(src_file),
                    "--category",
                    "image",
                    "--rights-attested",
                    "--license-basis",
                    "customer-owned",
                    "--attested-by",
                    "Jane Doe",
                    "--tags",
                    "brand,hero",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["media_id"] == mid

        # show (human + --json)
        assert cli.main(["media", "show", mid]) == 0
        assert "customer-owned" in _out(console)
        capsys.readouterr()

        assert cli.main(["media", "show", mid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["object_key"] == item["object_key"]

        # download (--json)
        assert cli.main(["media", "download", mid, "-o", str(dl_file), "--json"]) == 0
        dl_out = json.loads(capsys.readouterr().out)
        assert dl_out["media_id"] == mid and dl_out["size_bytes"] == len(raw_bytes)
        assert dl_file.read_bytes() == raw_bytes

        # render (--json, --no-wait default)
        assert (
            cli.main(
                [
                    "media",
                    "render",
                    "Ocean Tides",
                    "--scene-media",
                    mid,
                    "--logo-media",
                    logo_id,
                    "--logo-corner",
                    "bottom-left",
                    "--music-media",
                    music_id,
                    "--music-gain-db",
                    "-15",
                    "--json",
                ]
            )
            == 0
        )
        job_out = json.loads(capsys.readouterr().out)
        assert job_out["id"] == job_id
        assert job_bodies[-1] == {
            "topic": "Ocean Tides",
            "template": "bold",
            "scene_media_ids": [mid],
            "logo_media_id": logo_id,
            "logo_corner": "bottom-left",
            "music_media_id": music_id,
            "music_gain_db": -15.0,
        }

        # delete (--yes --json, no prompt)
        assert cli.main(["media", "delete", mid, "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"deleted": True, "media_id": mid}


def test_media_cli_errors_and_help(monkeypatch, capsys, tmp_path: Path):
    missing_id = str(uuid.uuid4())
    src_file = tmp_path / "hero.png"
    src_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "media item not found"})

    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # Missing --rights-attested -> non-zero + structured JSON error on stderr
        rc = cli.main(["media", "upload", str(src_file), "--category", "image", "--json"])
        assert rc != 0
        captured = capsys.readouterr()
        assert captured.out == ""
        err = json.loads(captured.err)
        assert err["code"] == "validation_error"

        # Missing file -> non-zero
        rc = cli.main(
            ["media", "upload", str(tmp_path / "nope.png"), "--category", "image", "--rights-attested", "--json"]
        )
        assert rc != 0
        assert capsys.readouterr().out == ""

        # render with no media flags -> non-zero
        rc = cli.main(["media", "render", "Topic Only", "--json"])
        assert rc != 0
        assert capsys.readouterr().out == ""

        # 404 from API -> EXIT_NOT_FOUND (4)
        rc = cli.main(["media", "show", missing_id, "--json"])
        assert rc == cli_output.EXIT_NOT_FOUND
        captured = capsys.readouterr()
        assert captured.out == ""
        err_line = captured.err.strip().splitlines()[-1]
        assert json.loads(err_line)["status"] == 404

    # Whop-style group help works cleanly
    with pytest.raises(SystemExit) as exc:
        cli.main(["media", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    for sub in ("list", "upload", "show", "download", "delete", "render"):
        assert sub in help_text


def test_media_mcp_tools_wire_to_client(tmp_path: Path):
    pytest.importorskip("mcp")
    import anyio
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    tid = str(uuid.uuid4())
    mid = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    item = _sample_item(mid, tid)
    raw = b"\x89PNG\r\n\x1a\nMCP"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/media":
            return httpx.Response(200, json=[item])
        if request.method == "POST" and request.url.path == "/v1/media":
            return httpx.Response(201, json=item)
        if request.method == "GET" and request.url.path == f"/v1/media/items/{mid}":
            return httpx.Response(200, json=item)
        if request.method == "GET" and request.url.path == f"/v1/media/items/{mid}/content":
            return httpx.Response(200, content=raw)
        if request.method == "DELETE" and request.url.path == f"/v1/media/items/{mid}":
            return httpx.Response(200, json={"deleted": True, "media_id": mid})
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"id": job_id, "status": "queued"})
        return httpx.Response(404, json={"detail": "not found"})

    src = tmp_path / "logo.png"
    src.write_bytes(raw)
    saved = tmp_path / "out.png"

    c, http = _mock_client(handler)
    with http:
        server = build_server(client_factory=lambda: c)

        async def _run():
            async with create_connected_server_and_client_session(server._mcp_server) as session:
                res = await session.call_tool("list_library_media", {"category": "image"})
                assert not res.isError and json.loads(res.content[0].text)["media_id"] == mid

                res = await session.call_tool(
                    "upload_library_media",
                    {"file_path": str(src), "category": "image", "rights_attested": True},
                )
                assert not res.isError and json.loads(res.content[0].text)["media_id"] == mid

                res = await session.call_tool("get_library_media", {"media_id": mid})
                assert not res.isError and json.loads(res.content[0].text)["media_id"] == mid

                res = await session.call_tool("download_library_media", {"media_id": mid, "save_to": str(saved)})
                assert not res.isError
                r_dl = json.loads(res.content[0].text)
                assert r_dl["size_bytes"] == len(raw) and saved.read_bytes() == raw

                res = await session.call_tool(
                    "create_job_with_library_media",
                    {"topic": "MCP Media Video", "scene_media_ids": [mid]},
                )
                assert not res.isError and json.loads(res.content[0].text)["id"] == job_id

                res = await session.call_tool("delete_library_media", {"media_id": mid})
                assert not res.isError and json.loads(res.content[0].text) == {"deleted": True, "media_id": mid}

        anyio.run(_run)
