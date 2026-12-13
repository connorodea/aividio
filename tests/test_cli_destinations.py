"""CLI & MCP tests for `video-studio destinations`, `video-studio serve`, and `video-studio ingest`.

Verifies every command against a mocked HTTP Client (no DB shortcuts), checks `--json` single-document
stdout purity, non-TTY / `--yes` non-prompting behavior, semantic non-zero exit codes, and MCP tool wiring."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_http_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def test_destinations_cli_full_crud_and_deliveries(monkeypatch, capsys, console):  # noqa: F811
    dest_id = str(uuid.uuid4())
    delivery_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    seen: list[tuple[str, str, dict | None]] = []

    dest_doc = {
        "id": dest_id,
        "name": "prod-s3",
        "kind": "s3",
        "config": {"bucket": "customer-bucket", "region": "us-east-1", "prefix": "videos"},
        "has_credentials": True,
        "credential_keys": ["access_key_id", "secret_access_key"],
        "enabled": True,
        "created_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:00:00Z",
    }
    delivery_doc = {
        "id": delivery_id,
        "destination_id": dest_id,
        "job_id": job_id,
        "serve_asset_id": None,
        "source_file": "output.mp4",
        "remote_key": "videos/renders/output.mp4",
        "remote_url": "https://customer-bucket.s3.us-east-1.amazonaws.com/videos/renders/output.mp4",
        "status": "delivered",
        "attempts": 2,
        "next_attempt_at": "2026-12-12T10:05:00Z",
        "last_status_code": 200,
        "last_error": None,
        "receipt": {"etag": "abc123", "bytes_sent": 4096},
        "delivered_at": "2026-12-12T10:01:00Z",
        "created_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:01:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/v1/destinations":
            return httpx.Response(200, json=[dest_doc])
        if request.method == "POST" and request.url.path == "/v1/destinations":
            return httpx.Response(201, json=dest_doc)
        if request.method == "GET" and request.url.path == f"/v1/destinations/{dest_id}":
            return httpx.Response(200, json=dest_doc)
        if request.method == "PATCH" and request.url.path == f"/v1/destinations/{dest_id}":
            return httpx.Response(200, json={**dest_doc, "enabled": False})
        if request.method == "DELETE" and request.url.path == f"/v1/destinations/{dest_id}":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == f"/v1/destinations/{dest_id}/deliveries":
            return httpx.Response(200, json=[delivery_doc])
        if request.method == "GET" and request.url.path == f"/v1/destinations/deliveries/{delivery_id}":
            return httpx.Response(200, json=delivery_doc)
        if request.method == "POST" and request.url.path == f"/v1/destinations/deliveries/{delivery_id}/retry":
            return httpx.Response(200, json=delivery_doc)
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # list (human + --json)
        assert cli.main(["destinations", "list"]) == 0
        assert "prod-s3" in _out(console)
        capsys.readouterr()

        assert cli.main(["destinations", "list", "--kind", "s3", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [dest_doc]

        # create (--json)
        assert (
            cli.main(
                [
                    "destinations",
                    "create",
                    "prod-s3",
                    "--kind",
                    "s3",
                    "--bucket",
                    "customer-bucket",
                    "--region",
                    "us-east-1",
                    "--credentials",
                    '{"access_key_id":"AKIA1","secret_access_key":"SEC1"}',
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["id"] == dest_id

        # show (--json)
        assert cli.main(["destinations", "show", dest_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["name"] == "prod-s3"

        # update (--no-enabled --json)
        assert cli.main(["destinations", "update", dest_id, "--no-enabled", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["enabled"] is False

        # deliveries / delivery / retry
        assert cli.main(["destinations", "deliveries", dest_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)[0]["id"] == delivery_id

        assert cli.main(["destinations", "delivery", delivery_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "delivered"

        assert cli.main(["destinations", "retry", delivery_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["attempts"] == 2

        # delete --yes never prompts
        monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("--yes must never prompt"))
        assert cli.main(["destinations", "delete", dest_id, "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"id": dest_id, "deleted": True}


def test_serve_and_ingest_cli_commands(monkeypatch, capsys, console):  # noqa: F811
    asset_id = str(uuid.uuid4())
    render_id = str(uuid.uuid4())
    upload_id = str(uuid.uuid4())

    asset_doc = {
        "id": asset_id,
        "job_id": render_id,
        "upload_id": None,
        "kind": "render",
        "filename": "output.mp4",
        "content_type": "video/mp4",
        "storage_backend": "local",
        "size_bytes": 12345,
        "sha256": "ab" * 32,
        "width": 1080,
        "height": 1920,
        "duration_ms": 3000,
        "fps": 30.0,
        "video_codec": "h264",
        "audio_codec": "aac",
        "url": "https://cdn.example.com/output.mp4",
        "signed_url": "http://api.test/v1/serve/media/tok",
        "cdn_url": "https://cdn.example.com/output.mp4",
        "signed_url_ttl_s": 900,
        "retention_ttl_s": 86400,
        "expires_at": "2026-12-13T10:00:00Z",
        "expired": False,
        "meta": {},
        "created_at": "2026-12-12T10:00:00Z",
    }
    render_doc = {"render_id": render_id, "job_status": "succeeded", "assets": [asset_doc], "deliveries": []}
    transform_doc = {
        "source": {"upload_id": upload_id, "filename": "clip.mp4", "size_bytes": 50000, "sha256": "cd" * 32},
        "assets": [asset_doc],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/serve/assets":
            return httpx.Response(200, json=[asset_doc])
        if request.method == "GET" and request.url.path == f"/v1/serve/assets/{asset_id}":
            return httpx.Response(200, json=asset_doc)
        if request.method == "GET" and request.url.path == f"/v1/serve/renders/{render_id}":
            return httpx.Response(200, json=render_doc)
        if request.method == "DELETE" and request.url.path == f"/v1/serve/assets/{asset_id}":
            return httpx.Response(204)
        if request.method == "POST" and request.url.path == "/v1/ingest/transforms":
            payload = json.loads(request.content.decode())
            assert payload["upload_id"] == upload_id
            assert len(payload["transforms"]) == 2
            return httpx.Response(201, json=transform_doc)
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        assert cli.main(["serve", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [asset_doc]

        assert cli.main(["serve", "show", asset_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == asset_id

        assert cli.main(["serve", "render", render_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["render_id"] == render_id

        monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("non-TTY / --yes must not prompt"))
        assert cli.main(["serve", "delete", asset_id, "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"id": asset_id, "deleted": True}

        assert (
            cli.main(
                [
                    "ingest",
                    "transform",
                    "--upload-id",
                    upload_id,
                    "--cfr-proxy",
                    "--fps",
                    "30",
                    "--contact-sheet",
                    "--columns",
                    "2",
                    "--rows",
                    "2",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["assets"][0]["id"] == asset_id


def test_destinations_and_serve_cli_errors_return_semantic_exit_codes(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/serve/assets/"):
            return httpx.Response(404, json={"detail": "serve asset not found"})
        if request.url.path == "/v1/destinations":
            return httpx.Response(422, json={"detail": "refusing non-public address"})
        return httpx.Response(500, json={"detail": "boom"})

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        rc_404 = cli.main(["serve", "show", str(uuid.uuid4()), "--json"])
        assert rc_404 == cli_output.EXIT_NOT_FOUND
        err_404 = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert err_404["status"] == 404

        rc_422 = cli.main(
            [
                "destinations",
                "create",
                "bad",
                "--kind",
                "http_push",
                "--url",
                "https://127.0.0.1/x",
                "--json",
            ]
        )
        assert rc_422 == cli_output.EXIT_VALIDATION
        err_422 = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert err_422["status"] == 422

        # Missing both --upload-id and --url -> EXIT_USAGE (2)
        rc_usage = cli.main(["ingest", "transform", "--cfr-proxy", "--json"])
        assert rc_usage == cli_output.EXIT_USAGE
        assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["code"] == "usage_error"


def test_mcp_destinations_serve_and_ingest_tools():
    pytest.importorskip("mcp")
    import anyio
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    dest_id = str(uuid.uuid4())
    asset_id = str(uuid.uuid4())
    render_id = str(uuid.uuid4())
    delivery_id = str(uuid.uuid4())
    upload_id = str(uuid.uuid4())
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/ingest/transforms":
            return httpx.Response(201, json={"source": {"filename": "a.mp4"}, "assets": [{"id": asset_id}]})
        if request.method == "GET" and request.url.path == "/v1/serve/assets":
            return httpx.Response(200, json=[{"id": asset_id}])
        if request.method == "GET" and request.url.path == f"/v1/serve/assets/{asset_id}":
            return httpx.Response(200, json={"id": asset_id})
        if request.method == "GET" and request.url.path == f"/v1/serve/renders/{render_id}":
            return httpx.Response(200, json={"render_id": render_id, "assets": [], "deliveries": []})
        if request.method == "DELETE" and request.url.path == f"/v1/serve/assets/{asset_id}":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/v1/destinations":
            return httpx.Response(200, json=[{"id": dest_id}])
        if request.method == "POST" and request.url.path == "/v1/destinations":
            return httpx.Response(201, json={"id": dest_id, "name": "s3-1"})
        if request.method == "GET" and request.url.path == f"/v1/destinations/{dest_id}":
            return httpx.Response(200, json={"id": dest_id})
        if request.method == "DELETE" and request.url.path == f"/v1/destinations/{dest_id}":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == f"/v1/destinations/{dest_id}/deliveries":
            return httpx.Response(200, json=[{"id": delivery_id}])
        if request.method == "POST" and request.url.path == f"/v1/destinations/deliveries/{delivery_id}/retry":
            return httpx.Response(200, json={"id": delivery_id, "status": "delivered"})
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)

    async def run_calls():
        server = build_server(lambda: c)
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            r1 = await session.call_tool(
                "create_ingest_transform",
                {"upload_id": upload_id, "transforms": [{"kind": "thumbnail"}]},
            )
            r2 = await session.call_tool("list_serve_assets", {})
            r3 = await session.call_tool("get_serve_asset", {"asset_id": asset_id})
            r4 = await session.call_tool("get_serve_render_assets", {"render_id": render_id})
            r5 = await session.call_tool("delete_serve_asset", {"asset_id": asset_id})
            r6 = await session.call_tool("list_destinations", {})
            r7 = await session.call_tool(
                "create_destination",
                {
                    "name": "s3-1",
                    "kind": "s3",
                    "config": {"bucket": "b"},
                    "credentials": {"access_key_id": "a", "secret_access_key": "b"},
                },
            )
            r8 = await session.call_tool("get_destination", {"destination_id": dest_id})
            r9 = await session.call_tool("list_destination_deliveries", {"destination_id": dest_id})
            r10 = await session.call_tool("retry_destination_delivery", {"delivery_id": delivery_id})
            r11 = await session.call_tool("delete_destination", {"destination_id": dest_id})
            return [r1, r2, r3, r4, r5, r6, r7, r8, r9, r10, r11]

    with http:
        results = anyio.run(run_calls)

    assert all(not r.isError for r in results)
    assert len(seen) == 11
