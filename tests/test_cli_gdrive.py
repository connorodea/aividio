"""Unit tests for `video-studio gdrive` CLI group (mocked HTTP, --json purity, non-TTY safety, error exits)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

CONN_ID = "gconn_1234567890abcdef"
WATCH_ID = "gwatch_1234567890abcdef"
ITEM_ID = "gitem_1234567890abcdef"
JOB_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

SAMPLE_CONN: dict[str, Any] = {
    "connection_id": CONN_ID,
    "tenant_id": "11111111-1111-4111-8111-111111111111",
    "account_email": "ops@example.com",
    "granted_scopes": ["https://www.googleapis.com/auth/drive.file"],
    "has_refresh_token": True,
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}

SAMPLE_WATCH: dict[str, Any] = {
    "watch_id": WATCH_ID,
    "tenant_id": "11111111-1111-4111-8111-111111111111",
    "connection_id": CONN_ID,
    "name": "Daily Intake",
    "input_folder_id": "folder_in_001",
    "output_folder_id": "folder_out_002",
    "template": "bold",
    "voice": None,
    "clips_count": 3,
    "plan_name": "pro",
    "paused": False,
    "last_polled_at": None,
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}

SAMPLE_SYNC: dict[str, Any] = {
    "watch_id": WATCH_ID,
    "skipped_paused": False,
    "discovered_count": 1,
    "downloaded_count": 1,
    "jobs_created_count": 1,
    "duplicates_skipped": 0,
    "failed_count": 0,
    "created_job_ids": [JOB_ID],
}

SAMPLE_ITEM: dict[str, Any] = {
    "item_id": ITEM_ID,
    "tenant_id": "11111111-1111-4111-8111-111111111111",
    "watch_id": WATCH_ID,
    "drive_file_id": "drv_src_001",
    "drive_file_name": "clip.mp4",
    "mime_type": "video/mp4",
    "content_fingerprint": "md5:abc",
    "source_size_bytes": 4096,
    "source_md5": "abc",
    "source_sha256": "a" * 64,
    "state": "job_created",
    "job_id": JOB_ID,
    "output_drive_file_id": None,
    "caption_drive_file_id": None,
    "manifest_drive_file_id": None,
    "output_sha256": None,
    "error_message": None,
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}

SAMPLE_WRITEBACK: dict[str, Any] = {
    "item_id": ITEM_ID,
    "watch_id": WATCH_ID,
    "job_id": JOB_ID,
    "output_drive_file_id": "drv_out_001",
    "caption_drive_file_id": "drv_srt_002",
    "manifest_drive_file_id": "drv_man_003",
    "output_sha256": "b" * 64,
    "web_view_link": "https://drive.google.com/file/d/drv_out_001/view",
}


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler) -> None:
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
    monkeypatch.setenv("VS_API_URL", "http://test.local")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def test_gdrive_cli_all_commands_json_and_http_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        params = dict(req.url.params)
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        calls.append((req.method, path, {"params": params, "body": body}))

        if req.method == "POST" and path == "/v1/gdrive/oauth/authorize-url":
            return httpx.Response(
                200,
                json={
                    "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?scope=drive.file",
                    "scopes": ["https://www.googleapis.com/auth/drive.file"],
                },
            )
        if req.method == "POST" and path == "/v1/gdrive/connections":
            return httpx.Response(201, json=SAMPLE_CONN)
        if req.method == "GET" and path == "/v1/gdrive/connections":
            return httpx.Response(200, json=[SAMPLE_CONN])
        if req.method == "GET" and path == f"/v1/gdrive/connections/{CONN_ID}":
            return httpx.Response(200, json=SAMPLE_CONN)
        if req.method == "PATCH" and path == f"/v1/gdrive/connections/{CONN_ID}":
            return httpx.Response(200, json=SAMPLE_CONN)
        if req.method == "DELETE" and path == f"/v1/gdrive/connections/{CONN_ID}":
            return httpx.Response(200, json={"deleted": True, "connection_id": CONN_ID})
        if req.method == "POST" and path == "/v1/gdrive/watches":
            return httpx.Response(201, json=SAMPLE_WATCH)
        if req.method == "GET" and path == "/v1/gdrive/watches":
            return httpx.Response(200, json=[SAMPLE_WATCH])
        if req.method == "GET" and path == f"/v1/gdrive/watches/{WATCH_ID}":
            return httpx.Response(200, json=SAMPLE_WATCH)
        if req.method == "PATCH" and path == f"/v1/gdrive/watches/{WATCH_ID}":
            return httpx.Response(200, json={**SAMPLE_WATCH, "paused": True})
        if req.method == "DELETE" and path == f"/v1/gdrive/watches/{WATCH_ID}":
            return httpx.Response(200, json={"deleted": True, "watch_id": WATCH_ID})
        if req.method == "POST" and path == f"/v1/gdrive/watches/{WATCH_ID}/sync":
            return httpx.Response(200, json=SAMPLE_SYNC)
        if req.method == "GET" and path == "/v1/gdrive/items":
            return httpx.Response(200, json=[SAMPLE_ITEM])
        if req.method == "GET" and path == f"/v1/gdrive/items/{ITEM_ID}":
            return httpx.Response(200, json=SAMPLE_ITEM)
        if req.method == "POST" and path == f"/v1/gdrive/items/{ITEM_ID}/writeback":
            return httpx.Response(200, json=SAMPLE_WRITEBACK)
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    tok_file = tmp_path / "gdrive.tok"
    tok_file.write_text("ya29.file_token\n", encoding="utf-8")
    tok_file.chmod(0o600)
    ref_file = tmp_path / "gdrive.ref"
    ref_file.write_text("1//file_refresh\n", encoding="utf-8")
    ref_file.chmod(0o600)

    def _run(argv: list[str]) -> Any:
        rc = cli.main(argv)
        assert rc == cli_output.EXIT_OK
        out = capsys.readouterr()
        assert "\x1b[" not in out.out
        return json.loads(out.out)

    au = _run(
        [
            "gdrive",
            "authorize-url",
            "--client-id",
            "cid-1",
            "--redirect-uri",
            "https://studio.example.com/cb",
            "--state",
            "csrf-1234",
            "--code-challenge",
            "challenge-1234",
            "--json",
        ]
    )
    assert "authorize_url" in au

    created_conn = _run(
        [
            "gdrive",
            "connections",
            "create",
            "--token-file",
            str(tok_file),
            "--refresh-token-file",
            str(ref_file),
            "--email",
            "ops@example.com",
            "--json",
        ]
    )
    assert created_conn["connection_id"] == CONN_ID
    assert calls[-1][2]["body"]["access_token"] == "ya29.file_token"
    assert calls[-1][2]["body"]["refresh_token"] == "1//file_refresh"

    assert _run(["gdrive", "connections", "list", "--json"])[0]["connection_id"] == CONN_ID
    assert _run(["gdrive", "connections", "show", CONN_ID, "--json"])["connection_id"] == CONN_ID

    monkeypatch.setattr("sys.stdin", io.StringIO("ya29.stdin_rotated\n"))
    assert _run(["gdrive", "connections", "update", CONN_ID, "--token-stdin", "--json"])["connection_id"] == CONN_ID
    assert calls[-1][2]["body"]["access_token"] == "ya29.stdin_rotated"

    assert _run(["gdrive", "connections", "delete", CONN_ID, "--yes", "--json"])["deleted"] is True

    created_watch = _run(
        [
            "gdrive",
            "watches",
            "create",
            "--connection-id",
            CONN_ID,
            "--input-folder",
            "folder_in_001",
            "--output-folder",
            "folder_out_002",
            "--name",
            "Daily Intake",
            "--json",
        ]
    )
    assert created_watch["watch_id"] == WATCH_ID
    assert _run(["gdrive", "watches", "list", "--json"])[0]["watch_id"] == WATCH_ID
    assert _run(["gdrive", "watches", "show", WATCH_ID, "--json"])["watch_id"] == WATCH_ID
    assert _run(["gdrive", "watches", "update", WATCH_ID, "--pause", "--json"])["paused"] is True
    assert _run(["gdrive", "watches", "sync", WATCH_ID, "--json"])["jobs_created_count"] == 1
    assert _run(["gdrive", "watches", "delete", WATCH_ID, "--yes", "--json"])["deleted"] is True

    assert _run(["gdrive", "items", "list", "--watch-id", WATCH_ID, "--json"])[0]["item_id"] == ITEM_ID
    assert calls[-1][2]["params"] == {"watch_id": WATCH_ID}
    assert _run(["gdrive", "items", "show", ITEM_ID, "--json"])["item_id"] == ITEM_ID

    wb = _run(["gdrive", "items", "writeback", ITEM_ID, "--approve", "--include-manifest", "--json"])
    assert wb["output_drive_file_id"] == "drv_out_001"
    assert calls[-1][2]["body"]["approved"] is True
    assert calls[-1][2]["body"]["include_manifest_json"] is True


def test_gdrive_cli_errors_and_approval_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Drive folder watch not found"})

    _install_mock_http(monkeypatch, handler)

    def _last_err_json() -> dict[str, Any]:
        captured = capsys.readouterr()
        assert captured.out == ""
        lines = [line for line in captured.err.splitlines() if line.strip()]
        return json.loads(lines[-1])

    # Missing token file -> non-zero usage exit
    rc_missing = cli.main(["gdrive", "connections", "create", "--token-file", str(tmp_path / "missing.tok"), "--json"])
    assert rc_missing == cli_output.EXIT_USAGE
    err_doc = _last_err_json()
    assert err_doc["code"] == "usage_error"

    # Empty watch update -> non-zero usage exit
    rc_empty = cli.main(["gdrive", "watches", "update", WATCH_ID, "--json"])
    assert rc_empty == cli_output.EXIT_USAGE
    _last_err_json()

    # Writeback in --json mode without --approve/--yes -> rejected before HTTP call
    rc_unapproved = cli.main(["gdrive", "items", "writeback", ITEM_ID, "--json"])
    assert rc_unapproved == cli_output.EXIT_USAGE
    err_wb = _last_err_json()
    assert "approval" in err_wb["message"].lower()

    # HTTP 404 -> EXIT_NOT_FOUND
    rc_404 = cli.main(["gdrive", "watches", "show", "gwatch_missing", "--json"])
    assert rc_404 == cli_output.EXIT_NOT_FOUND
    err_404 = _last_err_json()
    assert err_404["status"] == 404

    # Whop-style help works cleanly with NO_COLOR
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["gdrive", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio gdrive" in help_out
    assert "connections" in help_out
    assert "watches" in help_out
    assert "items" in help_out
