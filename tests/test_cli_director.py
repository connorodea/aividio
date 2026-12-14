"""Unit tests for `video-studio director run | list | status | log | approve | download`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

RUN_ID = "11111111-1111-4111-8111-111111111111"

SAMPLE_RUN: dict[str, Any] = {
    "id": RUN_ID,
    "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
    "format": "16:9",
    "target_duration_s": 300,
    "channel_id": None,
    "model": "anthropic/claude-opus-5.5",
    "budget_usd": 10.0,
    "spent_usd": 0.10,
    "status": "awaiting_approval",
    "stage": "approval",
    "progress": 0.95,
    "task_list": [{"id": "T01", "phase": "topic_gate", "title": "Topic gate", "status": "done"}],
    "style_frame": {"name": "Editorial Engraving"},
    "artifact_manifest": {"output.mp4": f"/v1/director/runs/{RUN_ID}/files/output.mp4"},
    "approval_note": None,
    "approved_at": None,
    "error": None,
    "created_at": "2026-12-13T10:00:00Z",
    "started_at": "2026-12-13T10:00:01Z",
    "finished_at": None,
    "updated_at": "2026-12-13T10:05:00Z",
}

SAMPLE_EVENTS: list[dict[str, Any]] = [
    {
        "id": 1,
        "run_id": RUN_ID,
        "event_type": "director.started",
        "stage": "plan",
        "payload": {"task_count": 13},
        "created_at": "2026-12-13T10:00:01Z",
    },
    {
        "id": 2,
        "run_id": RUN_ID,
        "event_type": "director.awaiting_approval",
        "stage": "approval",
        "payload": {"total_cost_usd": 0.10},
        "created_at": "2026-12-13T10:05:00Z",
    },
]

SAMPLE_LOG: dict[str, Any] = {
    "run_id": RUN_ID,
    "model": "anthropic/claude-opus-5.5",
    "factcheck": {"claims": [{"claim_id": "C01", "verdict": "true"}], "checked_before_narration": True},
    "vision_passes": [{"pass_number": 1, "all_passed": True}],
    "whole_video_review": {"passed": True, "black_frames_count": 0},
    "audio_qc": {"master_lufs": -14.2, "sidechain_ducked": True},
    "publish_kit": {"description_chars": 420},
    "cost_log": [{"provider": "fal", "model": "fal-ai/nano-banana-pro", "settled_usd": 0.15}],
    "total_cost_usd": 0.15,
    "not_verified": ["Audio listening quality: nobody listened by ear."],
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


def test_director_cli_all_commands_and_json_purity(monkeypatch, capsys, tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "POST" and req.url.path == "/v1/director/runs":
            body = json.loads(req.content)
            assert body["brief"].startswith("Why the U.S. House")
            assert body["format"] == "16:9"
            assert body["budget_usd"] == 10.0
            return httpx.Response(201, json=SAMPLE_RUN)
        if req.method == "GET" and req.url.path == "/v1/director/runs":
            return httpx.Response(200, json=[SAMPLE_RUN])
        if req.method == "GET" and req.url.path == f"/v1/director/runs/{RUN_ID}":
            return httpx.Response(200, json=SAMPLE_RUN)
        if req.method == "GET" and req.url.path == f"/v1/director/runs/{RUN_ID}/events":
            return httpx.Response(200, json=SAMPLE_EVENTS)
        if req.method == "GET" and req.url.path == f"/v1/director/runs/{RUN_ID}/log":
            return httpx.Response(200, json=SAMPLE_LOG)
        if req.method == "POST" and req.url.path == f"/v1/director/runs/{RUN_ID}/approve":
            body = json.loads(req.content)
            assert body["decision"] == "approve"
            return httpx.Response(200, json={**SAMPLE_RUN, "status": "approved", "approval_note": body["note"]})
        if req.method == "GET" and req.url.path == f"/v1/director/runs/{RUN_ID}/files/SOURCES.md":
            return httpx.Response(200, content=b"# Sources\n1. Census Bureau\n")
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    # 1. director run --json
    rc, out, _ = _run(
        [
            "director",
            "run",
            "Why the U.S. House has been frozen at 435 seats since 1929",
            "--format",
            "16:9",
            "--duration",
            "300",
            "--budget",
            "10",
            "--style",
            "Editorial Engraving",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert json.loads(out)["id"] == RUN_ID

    # 2. director list --json
    rc, out, _ = _run(["director", "list", "--status", "awaiting_approval", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)[0]["id"] == RUN_ID

    # 3. director status --events --json
    rc, out, _ = _run(["director", "status", RUN_ID, "--events", "--json"], capsys)
    assert rc == 0
    status_doc = json.loads(out)
    assert status_doc["run"]["id"] == RUN_ID
    assert len(status_doc["events"]) == 2

    # 4. director log (full + section filter)
    rc, out, _ = _run(["director", "log", RUN_ID, "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["factcheck"]["checked_before_narration"] is True

    rc, out, _ = _run(["director", "log", RUN_ID, "--section", "costs", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["total_cost_usd"] == 0.15

    # 5. director approve --yes --json (never prompts)
    rc, out, _ = _run(["director", "approve", RUN_ID, "--note", "Looks great", "--yes", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["status"] == "approved"

    # 6. director download --json
    dest = tmp_path / "SOURCES.md"
    rc, out, _ = _run(["director", "download", RUN_ID, "SOURCES.md", "-o", str(dest), "--json"], capsys)
    assert rc == 0
    assert dest.read_text(encoding="utf-8").startswith("# Sources")
    assert json.loads(out)["filename"] == "SOURCES.md"

    assert ("POST", "/v1/director/runs") in seen
    assert ("POST", f"/v1/director/runs/{RUN_ID}/approve") in seen


def test_director_cli_returns_nonzero_on_http_error(monkeypatch, capsys):
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"detail": "budget cap exceeded"})

    _install_mock_http(monkeypatch, handler)
    rc, out, err = _run(["director", "run", "Why the House is frozen at 435 seats", "--json"], capsys)
    assert rc == 6
    assert out == ""
    err_lines = [ln for ln in err.splitlines() if ln.strip()]
    err_doc = json.loads(err_lines[-1])
    assert err_doc["status"] == 429
    assert "error" in err_doc
