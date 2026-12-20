"""Unit tests for `video-studio demo-capture ...` CLI commands and `Client.demo_capture_*` HTTP methods."""

# ruff: noqa: F811

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import FakeClient, console, use_client  # noqa: F401
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError

FIXTURE_OUT = {
    "seed": 42,
    "workspace_name": "Northstar Synthetic Studio",
    "operator_email": "demo-42@synthetic.invalid",
    "projects": [{"id": "proj-1", "title": "Ocean Currents"}],
    "ui_elements": [{"selector": "#nav-create-job", "text": "New Short Job"}],
}

SCRIPT_OUT = {
    "plan": {"plan_id": "studio-walkthrough-42", "title": "Walkthrough", "steps": []},
    "fixture": FIXTURE_OUT,
    "script": "// synthetic playwright script\nconsole.log('ok');\n",
    "script_sha256": "a" * 64,
}

CROP_OUT = {
    "src_width": 1920,
    "src_height": 1080,
    "dst_width": 1080,
    "dst_height": 1920,
    "safe_margin_px": 48,
    "all_controls_in_frame": True,
    "crop_windows": [
        {
            "crop_x": 0,
            "crop_y": 0,
            "crop_w": 1080,
            "crop_h": 1920,
            "scaled_w": 3414,
            "scaled_h": 1920,
            "control_in_frame_ratio": 1.0,
        }
    ],
}

RUN_OUT = {
    "run_id": "demo_run_42",
    "tenant_id": "tenant-1",
    "title": "Walkthrough",
    "seed": 42,
    "status": "succeeded",
    "artifacts": ["capture_runner.mjs", "demo_vertical_1080x1920.mp4", "timeline.json", "verify.json"],
    "has_vertical_mp4": True,
    "has_landscape_mp4": True,
    "has_timeline": True,
    "has_verify": True,
    "has_diagnostic_frame": False,
    "error": None,
    "created_at": "2026-12-13T00:00:00+00:00",
    "finished_at": "2026-12-13T00:00:04+00:00",
    "verification": {
        "ok": True,
        "run_id": "demo_run_42",
        "vertical": {
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
            "mean_volume_db": -16.4,
            "caption_word_coverage": 1.0,
        },
    },
}

TIMELINE_OUT = {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "duration_ms": 6000,
    "assets": [
        {
            "id": "v0",
            "provenance": {
                "source": "demo-capture",
                "license": "synthetic-first-party",
                "author": "video-studio-demo-capture",
            },
        }
    ],
    "items": [],
}


def test_demo_capture_help_is_whop_style(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["demo-capture", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio demo-capture —" in out
    for sub in ("fixture", "script", "plan-crop", "run", "list", "show", "timeline", "verify", "download"):
        assert sub in out


def test_demo_capture_fixture_json_and_human(console, use_client, capsys):
    c = use_client(FakeClient(demo_capture_fixture=FIXTURE_OUT))
    assert cli.main(["demo-capture", "fixture", "--seed", "42", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == FIXTURE_OUT
    assert c.calls == [("demo_capture_fixture", (), {"seed": 42})]

    assert cli.main(["demo-capture", "fixture", "--seed", "42"]) == 0


def test_demo_capture_script_writes_atomic_and_respects_yes(console, use_client, capsys, tmp_path: Path):
    out_mjs = tmp_path / "capture.mjs"
    c = use_client(FakeClient(demo_capture_script=SCRIPT_OUT))

    assert cli.main(["demo-capture", "script", "--seed", "42", "-o", str(out_mjs), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["written_to"] == str(out_mjs)
    assert out_mjs.read_text(encoding="utf-8") == SCRIPT_OUT["script"]
    assert c.calls[0] == ("demo_capture_script", (), {"seed": 42, "plan": None, "step_duration_ms": 2000})

    # Refuses overwrite without --yes
    rc = cli.main(["demo-capture", "script", "--seed", "42", "-o", str(out_mjs), "--json"])
    assert rc != 0
    assert "error" in json.loads(capsys.readouterr().err)

    # Overwrites cleanly with --yes
    assert cli.main(["demo-capture", "script", "--seed", "42", "-o", str(out_mjs), "--yes", "--json"]) == 0


def test_demo_capture_plan_crop_positive_and_negative(console, use_client, capsys, tmp_path: Path):
    boxes_file = tmp_path / "boxes.json"
    boxes_file.write_text(json.dumps([{"x": 40, "y": 180, "width": 240, "height": 56}]), encoding="utf-8")
    c = use_client(FakeClient(demo_capture_plan_crop=CROP_OUT))

    assert cli.main(["demo-capture", "plan-crop", "--boxes-file", str(boxes_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == CROP_OUT
    assert c.calls[0][0] == "demo_capture_plan_crop"

    # Negative: missing file
    rc = cli.main(["demo-capture", "plan-crop", "--boxes-file", str(tmp_path / "missing.json"), "--json"])
    assert rc != 0
    assert "error" in json.loads(capsys.readouterr().err)

    # Negative: invalid JSON array
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{}", encoding="utf-8")
    rc2 = cli.main(["demo-capture", "plan-crop", "--boxes-file", str(bad_file), "--json"])
    assert rc2 != 0


def test_demo_capture_run_list_show_timeline_verify_and_download(console, use_client, capsys, tmp_path: Path):
    dl_mp4 = tmp_path / "vertical.mp4"

    def _fake_download(run_id: str, artifact: str, dest: Path) -> Path:
        dest.write_bytes(b"fake-mp4-bytes")
        return dest

    c = use_client(
        FakeClient(
            demo_capture_run=RUN_OUT,
            demo_capture_runs=[RUN_OUT],
            demo_capture_get_run=RUN_OUT,
            demo_capture_timeline=TIMELINE_OUT,
            demo_capture_verify=RUN_OUT["verification"],
        )
    )
    c.demo_capture_download_artifact = _fake_download

    # run + download vertical
    assert (
        cli.main(
            [
                "demo-capture",
                "run",
                "--seed",
                "42",
                "--no-landscape",
                "--download-vertical",
                str(dl_mp4),
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["run_id"] == "demo_run_42"
    assert run_payload["downloaded_vertical_to"] == str(dl_mp4)
    assert dl_mp4.read_bytes() == b"fake-mp4-bytes"

    # list
    assert cli.main(["demo-capture", "list", "--limit", "10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [RUN_OUT]

    # show
    assert cli.main(["demo-capture", "show", "demo_run_42", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "demo_run_42"

    # timeline + write to file
    tl_file = tmp_path / "timeline.json"
    assert (
        cli.main(["demo-capture", "timeline", "demo_run_42", "--variant", "vertical", "-o", str(tl_file), "--json"])
        == 0
    )
    tl_payload = json.loads(capsys.readouterr().out)
    assert tl_payload["written_to"] == str(tl_file)
    assert json.loads(tl_file.read_text(encoding="utf-8"))["width"] == 1080

    # verify
    assert cli.main(["demo-capture", "verify", "demo_run_42", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # download
    art_out = tmp_path / "diag.png"
    assert (
        cli.main(["demo-capture", "download", "demo_run_42", "diagnostic_frame.png", "-o", str(art_out), "--json"]) == 0
    )
    dl_payload = json.loads(capsys.readouterr().out)
    assert dl_payload["artifact"] == "diagnostic_frame.png"
    assert dl_payload["size_bytes"] == len(b"fake-mp4-bytes")

    # download refuses overwrite without --yes
    rc_exists = cli.main(
        ["demo-capture", "download", "demo_run_42", "diagnostic_frame.png", "-o", str(art_out), "--json"]
    )
    assert rc_exists != 0

    assert any(call[0] == "demo_capture_run" for call in c.calls)


def test_demo_capture_cli_surfaces_http_errors_nonzero(console, use_client, capsys):
    use_client(FakeClient(demo_capture_run=ClientError("HTTP 422: assertion failed", status=422)))
    rc = cli.main(["demo-capture", "run", "--json"])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["status"] == 422


def test_client_demo_capture_http_methods(tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/demo-captures/fixture":
            return httpx.Response(200, json=FIXTURE_OUT)
        if request.url.path == "/v1/demo-captures/script":
            return httpx.Response(200, json=SCRIPT_OUT)
        if request.url.path == "/v1/demo-captures/plan-crop":
            return httpx.Response(200, json=CROP_OUT)
        if request.method == "POST" and request.url.path == "/v1/demo-captures/runs":
            return httpx.Response(201, json=RUN_OUT)
        if request.method == "GET" and request.url.path == "/v1/demo-captures/runs":
            return httpx.Response(200, json=[RUN_OUT])
        if request.url.path == "/v1/demo-captures/runs/demo_run_42":
            return httpx.Response(200, json=RUN_OUT)
        if request.url.path == "/v1/demo-captures/runs/demo_run_42/timeline":
            return httpx.Response(200, json=TIMELINE_OUT)
        if request.url.path == "/v1/demo-captures/runs/demo_run_42/verify":
            return httpx.Response(200, json=RUN_OUT["verification"])
        if request.url.path == "/v1/demo-captures/runs/demo_run_42/artifacts/demo_vertical_1080x1920.mp4":
            return httpx.Response(200, content=b"mp4data", headers={"content-type": "video/mp4"})
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(handler))
    client = Client(ClientConfig("http://testserver", "key-1"), http=http)

    assert client.demo_capture_fixture(seed=42)["seed"] == 42
    assert client.demo_capture_script(seed=42)["script_sha256"] == "a" * 64
    assert client.demo_capture_plan_crop([{"x": 10, "y": 10, "width": 100, "height": 50}])["all_controls_in_frame"]
    assert client.demo_capture_run(seed=42)["run_id"] == "demo_run_42"
    assert len(client.demo_capture_runs()) == 1
    assert client.demo_capture_get_run("demo_run_42")["status"] == "succeeded"
    assert client.demo_capture_timeline("demo_run_42", variant="vertical")["width"] == 1080
    assert client.demo_capture_verify("demo_run_42")["ok"] is True

    dest = tmp_path / "out.mp4"
    saved = client.demo_capture_download_artifact("demo_run_42", "demo_vertical_1080x1920.mp4", dest)
    assert saved == dest
    assert dest.read_bytes() == b"mp4data"
    assert len(seen) == 9
