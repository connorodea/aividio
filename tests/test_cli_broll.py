"""Tests for `video-studio broll layouts | plan | compose | manifest` over mocked HTTP."""

from __future__ import annotations

import json
import sys

import httpx
import pytest
from rich.console import Console

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

UPLOAD_ID = "11111111-2222-4333-8444-555555555555"
JOB_ID = "22222222-3333-4444-8555-666666666666"

LAYOUTS_PAYLOAD = [
    {"id": "full", "aliases": ["cover"], "description": "Full-frame cover cutaway."},
    {"id": "split-50", "aliases": ["split", "split_50_50"], "description": "50/50 vertical split screen."},
    {"id": "pip-br", "aliases": ["pip"], "description": "Bottom-right picture-in-picture inset."},
]

PLAN_PAYLOAD = {
    "upload_id": UPLOAD_ID,
    "duration_ms": 9000,
    "frequency": 60,
    "default_layout": "full",
    "insert_count": 3,
    "coverage_ms": 5400,
    "coverage_pct": 60.0,
    "planned": [
        {
            "start_ms": 1800,
            "end_ms": 3400,
            "duration_ms": 1600,
            "query": "mountain",
            "layout": "full",
            "requested_layout": "cover",
            "source_mode": "auto",
            "asset_upload_id": None,
        },
        {
            "start_ms": 4600,
            "end_ms": 6200,
            "duration_ms": 1600,
            "query": "ocean",
            "layout": "split-50",
            "requested_layout": "split_50_50",
            "source_mode": "manual",
            "asset_upload_id": None,
        },
        {
            "start_ms": 7200,
            "end_ms": 8400,
            "duration_ms": 1200,
            "query": "coffee",
            "layout": "pip-br",
            "requested_layout": "pip",
            "source_mode": "manual",
            "asset_upload_id": None,
        },
    ],
}

JOB_PAYLOAD = {
    "id": JOB_ID,
    "topic": "Uploaded talk",
    "template": "full",
    "kind": "broll_compose",
    "status": "queued",
    "stage": None,
    "progress": 0.0,
    "detail": None,
    "attempts": 0,
    "error": None,
    "result": None,
    "source_upload_id": UPLOAD_ID,
    "created_at": "2026-12-13T10:00:00Z",
    "started_at": None,
    "finished_at": None,
}

MANIFEST_PAYLOAD = {
    "job_id": JOB_ID,
    "source_upload_id": UPLOAD_ID,
    "frequency": 60,
    "duration_ms": 9000,
    "insert_count": 1,
    "inserts": [
        {
            "index": 0,
            "start_ms": 1800,
            "end_ms": 3400,
            "duration_ms": 1600,
            "query": "mountain",
            "layout": "full",
            "requested_layout": "cover",
            "source_mode": "auto",
            "asset_id": "broll_00",
            "path": "assets/broll_00.mp4",
            "container": "mov",
            "sha256": "a" * 64,
            "provenance": {
                "source": "tenant-library",
                "license": "CC0",
                "author": "Studio",
                "url": None,
                "upload_id": None,
            },
        }
    ],
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes, dict[str, str]]] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content, dict(request.headers)))
        return handler(request)

    http = httpx.Client(
        base_url="http://testserver",
        headers={"Authorization": "Bearer vs_test"},
        transport=httpx.MockTransport(_dispatch),
    )
    client = Client(ClientConfig("http://testserver", "vs_test"), http=http)
    console = Console(width=120, color_system=None, force_terminal=False)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    return requests


def test_broll_layouts_human_and_json(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/broll/layouts"
        return httpx.Response(200, json=LAYOUTS_PAYLOAD)

    _install_http_client(monkeypatch, handler)

    assert cli.main(["broll", "layouts"]) == 0
    out = capsys.readouterr().out
    assert "split-50" in out and "cover" in out and "pip-br" in out

    assert cli.main(["broll", "layouts", "--json"]) == 0
    raw = capsys.readouterr().out
    assert json.loads(raw) == LAYOUTS_PAYLOAD
    assert len(raw.strip().splitlines()) == 1


def test_broll_plan_flags_files_and_json(monkeypatch, capsys, tmp_path):
    words_file = tmp_path / "words.json"
    words_file.write_text(json.dumps([{"text": "mountain", "start_ms": 1800, "end_ms": 2200}]))
    manual_json = json.dumps([{"start_ms": 4600, "end_ms": 6200, "query": "ocean", "layout": "split_50_50"}])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/broll/plan"
        body = json.loads(request.content)
        assert body["upload_id"] == UPLOAD_ID
        assert body["frequency"] == 60
        assert body["default_layout"] == "cover"
        assert body["layout_cycle"] == ["cover", "split_50_50", "pip"]
        assert body["manual_inserts"][0]["layout"] == "split_50_50"
        assert body["words"][0]["text"] == "mountain"
        return httpx.Response(200, json=PLAN_PAYLOAD)

    _install_http_client(monkeypatch, handler)

    rc = cli.main(
        [
            "broll",
            "plan",
            UPLOAD_ID,
            "--frequency",
            "60",
            "--layout",
            "cover",
            "--layout-cycle",
            "cover,split_50_50,pip",
            "--manual",
            manual_json,
            "--words-file",
            str(words_file),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "B-roll plan (3 inserts" in out and "split-50" in out and "pip-br" in out

    rc = cli.main(
        [
            "broll",
            "plan",
            UPLOAD_ID,
            "--frequency",
            "60",
            "--layout",
            "cover",
            "--layout-cycle",
            "cover,split_50_50,pip",
            "--manual",
            manual_json,
            "--words-file",
            str(words_file),
            "--json",
        ]
    )
    assert rc == 0
    raw = capsys.readouterr().out
    assert json.loads(raw) == PLAN_PAYLOAD
    assert len(raw.strip().splitlines()) == 1


def test_broll_plan_rejects_bad_frequency_and_404(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "upload not found"}))
    assert cli.main(["broll", "plan", UPLOAD_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "404" in captured.err

    # Invalid frequency > 100 exits with usage error (2).
    with pytest.raises(SystemExit) as exc:
        cli.main(["broll", "plan", UPLOAD_ID, "--frequency", "105"])
    assert exc.value.code == cli_output.EXIT_USAGE


def test_broll_compose_queues_with_idempotency_and_json(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/broll/jobs"
        assert request.headers.get("idempotency-key") == "broll-idem-1"
        body = json.loads(request.content)
        assert body["upload_id"] == UPLOAD_ID
        assert body["frequency"] == 50
        assert body["default_layout"] == "pip"
        assert body["burn_captions"] is False
        assert body["enable_procedural_fallback"] is False
        return httpx.Response(202, json=JOB_PAYLOAD)

    _install_http_client(monkeypatch, handler)

    rc = cli.main(
        [
            "--idempotency-key",
            "broll-idem-1",
            "broll",
            "compose",
            UPLOAD_ID,
            "--frequency",
            "50",
            "--layout",
            "pip",
            "--no-captions",
            "--no-procedural-fallback",
            "--json",
        ]
    )
    assert rc == 0
    raw = capsys.readouterr().out
    assert json.loads(raw)["id"] == JOB_ID
    assert len(raw.strip().splitlines()) == 1


def test_broll_compose_404_and_invalid_json_error(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "upload not found"}))
    assert cli.main(["broll", "compose", UPLOAD_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""

    assert cli.main(["broll", "compose", UPLOAD_ID, "--manual", "not-json", "--json"]) == cli_output.EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""


def test_broll_manifest_human_json_and_404(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v1/broll/jobs/{JOB_ID}/manifest"
        return httpx.Response(200, json=MANIFEST_PAYLOAD)

    _install_http_client(monkeypatch, handler)

    assert cli.main(["broll", "manifest", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert "broll_00" in out and "tenant-library" in out and "CC0" in out

    assert cli.main(["broll", "manifest", JOB_ID, "--json"]) == 0
    raw = capsys.readouterr().out
    assert json.loads(raw) == MANIFEST_PAYLOAD
    assert len(raw.strip().splitlines()) == 1

    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "job not found"}))
    assert cli.main(["broll", "manifest", JOB_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    assert capsys.readouterr().out == ""


def test_broll_help_whop_style(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["broll", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio broll" in out
    for cmd in ("layouts", "plan", "compose", "manifest"):
        assert cmd in out
