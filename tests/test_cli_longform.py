"""CLI tests for `video-studio longform` (VS-15-003): mocked HTTP via Client, --json, exit codes, non-TTY."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx

from video_studio import cli
from video_studio.client import Client, ClientConfig


def _install_mock_client(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _dispatch(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    http = httpx.Client(base_url="http://studio.test", transport=httpx.MockTransport(_dispatch))
    client = Client(ClientConfig(url="http://studio.test", api_key="vs_test_key"), http=http)
    monkeypatch.setattr(cli, "_client", lambda: client)
    return seen


def _job_payload(job_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": job_id,
        "topic": "Distributed worker queues explained",
        "template": "landscape-explainer",
        "kind": "longform",
        "status": "queued",
        "stage": None,
        "progress": 0.0,
        "detail": None,
        "attempts": 0,
        "error": None,
        "result": None,
        "orientation": "landscape",
        "aspect_ratio": "16:9",
        "canvas": [1920, 1080],
        "mode": "pipeline",
        "effective_max_duration_s": 600,
        "target_duration_s": 240,
        "decision_ref": "docs/DECISIONS.md",
    }
    base.update(overrides)
    return base


def test_longform_policy_and_templates_json_and_table(monkeypatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/v1/longform/policy":
            return httpx.Response(
                200,
                json={
                    "plan": "pro",
                    "longform_allowed": True,
                    "max_video_seconds": 600,
                    "shorts_max_seconds": 180,
                    "monthly_render_seconds": 6000,
                    "render_seconds_used": 120,
                    "render_seconds_remaining": 5880,
                    "max_concurrent_jobs": 3,
                    "jobs_running": 0,
                    "supported_orientations": ["9:16", "16:9"],
                    "decision_ref": "docs/DECISIONS.md",
                },
            )
        if req.method == "GET" and req.url.path == "/v1/longform/templates":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "landscape-explainer",
                        "name": "Landscape Explainer (16:9)",
                        "origin": "longform_builtin",
                        "aspect_ratio": "16:9",
                        "canvas": [1920, 1080],
                        "effective_max_duration_s": 600,
                        "allowed_on_plan": True,
                    }
                ],
            )
        return httpx.Response(404, json={"detail": "not found"})

    seen = _install_mock_client(monkeypatch, handler)

    rc = cli.main(["longform", "policy", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["plan"] == "pro"
    assert out["longform_allowed"] is True
    assert out["max_video_seconds"] == 600

    rc = cli.main(["longform", "policy"])
    assert rc == 0
    assert "600" in capsys.readouterr().out

    rc = cli.main(["longform", "templates", "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["id"] == "landscape-explainer"
    assert rows[0]["canvas"] == [1920, 1080]

    assert [r.url.path for r in seen] == [
        "/v1/longform/policy",
        "/v1/longform/policy",
        "/v1/longform/templates",
    ]


def test_longform_validate_ok_and_invalid_exit_code(monkeypatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if body.get("template") == "bold":
            return httpx.Response(
                200,
                json={
                    "valid": False,
                    "allowed": False,
                    "template": "bold",
                    "errors": ["template 'bold' is 9:16"],
                },
            )
        return httpx.Response(
            200,
            json={
                "valid": True,
                "allowed": True,
                "template": body["template"],
                "orientation": "landscape",
                "aspect_ratio": "16:9",
                "canvas": [1920, 1080],
                "effective_max_duration_s": 600,
                "estimated_duration_s": body.get("target_duration_s", 240),
                "quota": {"allowed": True},
                "errors": [],
            },
        )

    _install_mock_client(monkeypatch, handler)

    rc_ok = cli.main(
        [
            "longform",
            "validate",
            "--template",
            "landscape-explainer",
            "--orientation",
            "16:9",
            "--duration",
            "300",
            "--json",
        ]
    )
    assert rc_ok == 0
    data = json.loads(capsys.readouterr().out)
    assert data["valid"] is True and data["allowed"] is True

    rc_bad = cli.main(["longform", "validate", "--template", "bold", "--orientation", "16:9", "--json"])
    assert rc_bad == 7
    bad = json.loads(capsys.readouterr().out)
    assert bad["valid"] is False


def test_longform_create_list_show_cancel_verify_download(monkeypatch, capsys, tmp_path: Path) -> None:
    jid = str(uuid.uuid4())
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(
        json.dumps({"topic": "Longform Architecture Deep Dive", "template": "landscape-explainer"}),
        encoding="utf-8",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "POST" and path == "/v1/longform/jobs":
            assert req.headers.get("Idempotency-Key") == "lf-key-1"
            body = json.loads(req.content)
            assert body["target_duration_s"] == 240
            return httpx.Response(202, json=_job_payload(jid, topic=body["topic"]))
        if req.method == "GET" and path == "/v1/longform/jobs":
            return httpx.Response(200, json=[_job_payload(jid, status="succeeded")])
        if req.method == "GET" and path == f"/v1/longform/jobs/{jid}":
            return httpx.Response(200, json=_job_payload(jid, status="succeeded"))
        if req.method == "POST" and path == f"/v1/longform/jobs/{jid}/cancel":
            return httpx.Response(200, json=_job_payload(jid, status="cancelled"))
        if req.method == "GET" and path == f"/v1/longform/jobs/{jid}/verify":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "width": 1920,
                    "height": 1080,
                    "orientation": "landscape",
                    "aspect_ratio": "16:9",
                    "duration_ms": 182_000,
                    "video_codec": "h264",
                    "audio_codec": "aac",
                },
            )
        if req.method == "GET" and path == f"/v1/longform/jobs/{jid}/files/output.mp4":
            return httpx.Response(200, content=b"FAKE_MP4_BYTES", headers={"Content-Type": "video/mp4"})
        return httpx.Response(404, json={"detail": "long-form job not found"})

    _install_mock_client(monkeypatch, handler)

    assert (
        cli.main(
            [
                "--idempotency-key",
                "lf-key-1",
                "longform",
                "create",
                "--spec",
                str(spec_file),
                "--duration",
                "240",
                "--json",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["id"] == jid
    assert created["canvas"] == [1920, 1080]

    assert cli.main(["longform", "list", "--status", "succeeded", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["id"] == jid

    assert cli.main(["longform", "show", jid, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["aspect_ratio"] == "16:9"

    assert cli.main(["longform", "cancel", jid, "--yes", "--json"]) == 0
    cancelled = json.loads(capsys.readouterr().out)
    assert cancelled["status"] == "cancelled"

    assert cli.main(["longform", "verify", jid, "--json"]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] is True and verified["duration_ms"] == 182_000

    out_mp4 = tmp_path / "episode.mp4"
    assert cli.main(["longform", "download", jid, "--file", "output.mp4", "-o", str(out_mp4), "--yes", "--json"]) == 0
    dl = json.loads(capsys.readouterr().out)
    assert dl["size_bytes"] == len(b"FAKE_MP4_BYTES")
    assert out_mp4.read_bytes() == b"FAKE_MP4_BYTES"


def test_longform_cli_error_exit_codes(monkeypatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/404"):
            return httpx.Response(404, json={"detail": "long-form job not found"})
        if req.url.path == "/v1/longform/jobs":
            return httpx.Response(403, json={"detail": "plan 'free' allows shorts only"})
        return httpx.Response(429, json={"detail": "monthly render quota exceeded"}, headers={"Retry-After": "60"})

    _install_mock_client(monkeypatch, handler)

    assert cli.main(["longform", "show", "404", "--json"]) == 4
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    err_404 = json.loads(err_lines[-1])
    assert err_404["status"] == 404

    assert cli.main(["longform", "create", "--topic", "Long video on free plan", "--json"]) == 3
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    err_403 = json.loads(err_lines[-1])
    assert err_403["status"] == 403
