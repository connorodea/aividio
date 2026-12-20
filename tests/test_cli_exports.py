"""Tests for `video-studio exports create | files` and extended `video-studio export` over mocked HTTP."""

from __future__ import annotations

import json

import httpx
from rich.console import Console

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

SRC_JOB_ID = "11111111-2222-4333-8444-555555555555"
EXP_JOB_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa"

QUEUED_EXPORT_JOB = {
    "id": EXP_JOB_ID,
    "topic": "How tides work",
    "template": "bold",
    "source_job_id": SRC_JOB_ID,
    "status": "queued",
    "stage": None,
    "progress": 0.0,
    "detail": None,
    "attempts": 0,
    "error": None,
    "result": None,
    "created_at": "2026-12-13T10:00:00Z",
    "started_at": None,
    "finished_at": None,
    "options": {
        "export_preset": "portrait45",
        "export_fps": 60,
        "include_gif": True,
        "include_greenscreen_captions": True,
        "chroma_hex": "#00FF00",
    },
}

SUCCEEDED_EXPORT_JOB = {
    **QUEUED_EXPORT_JOB,
    "status": "succeeded",
    "progress": 1.0,
    "result": {
        "width": 1080,
        "height": 1350,
        "fps": 60,
        "duration_ms": 3000,
        "video_codec": "h264",
        "audio_codec": "aac",
        "size_bytes": 123456,
    },
}

FILES_RESPONSE = {
    "expires_in": 3600,
    "files": {
        "output.mp4": "http://testserver/v1/media/tok-mp4",
        "captions.srt": "http://testserver/v1/media/tok-srt",
        "captions.vtt": "http://testserver/v1/media/tok-vtt",
        "timeline.json": "http://testserver/v1/media/tok-tl",
        "preview.gif": "http://testserver/v1/media/tok-gif",
        "captions_greenscreen.mp4": "http://testserver/v1/media/tok-gs",
    },
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes]] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content))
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
    return requests


def test_exports_create_portrait45_60fps_gif_greenscreen_json(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{SRC_JOB_ID}/exports"
        body = json.loads(request.content)
        assert body["preset"] == "portrait45"
        assert body["fps"] == 60
        assert body["include_gif"] is True
        assert body["gif_width"] == 480
        assert body["gif_fps"] == 12
        assert body["gif_max_duration_ms"] == 8000
        assert body["include_greenscreen_captions"] is True
        assert body["chroma_hex"] == "#00AA00"
        return httpx.Response(202, json=QUEUED_EXPORT_JOB)

    reqs = _install_http_client(monkeypatch, handler)
    rc = cli.main(
        [
            "exports",
            "create",
            SRC_JOB_ID,
            "--preset",
            "portrait45",
            "--fps",
            "60",
            "--gif",
            "--gif-width",
            "480",
            "--gif-fps",
            "12",
            "--gif-max-duration-ms",
            "8000",
            "--greenscreen-captions",
            "--chroma-hex",
            "#00AA00",
            "--no-wait",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["id"] == EXP_JOB_ID
    assert len(captured.out.strip().splitlines()) == 1
    assert len(reqs) == 1


def test_exports_create_human_and_quiet_no_wait(monkeypatch, capsys):
    _install_http_client(monkeypatch, lambda _r: httpx.Response(202, json=QUEUED_EXPORT_JOB))
    rc = cli.main(
        [
            "exports",
            "create",
            SRC_JOB_ID,
            "--preset",
            "portrait45",
            "--fps",
            "60",
            "--gif",
            "--greenscreen-captions",
            "--no-wait",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert EXP_JOB_ID in out
    assert "portrait45" in out
    assert "60fps" in out

    rc = cli.main(["exports", "create", SRC_JOB_ID, "--preset", "portrait45", "--no-wait", "--quiet"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == EXP_JOB_ID


def test_exports_create_wait_json_downloads_all_artifacts(monkeypatch, capsys, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/v1/jobs/{SRC_JOB_ID}/exports":
            return httpx.Response(202, json=QUEUED_EXPORT_JOB)
        if request.method == "GET" and request.url.path == f"/v1/jobs/{EXP_JOB_ID}":
            return httpx.Response(200, json=SUCCEEDED_EXPORT_JOB)
        if request.method == "GET" and request.url.path == f"/v1/jobs/{EXP_JOB_ID}/files":
            return httpx.Response(200, json=FILES_RESPONSE)
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    _install_http_client(monkeypatch, handler)
    downloaded: list[tuple[str, str]] = []

    def fake_download(self, url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"ok")
        downloaded.append((url, dest.name))
        return dest

    monkeypatch.setattr(Client, "download", fake_download)

    rc = cli.main(
        [
            "exports",
            "create",
            SRC_JOB_ID,
            "--preset",
            "portrait45",
            "--fps",
            "60",
            "--gif",
            "--greenscreen-captions",
            "--out",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "succeeded"
    assert {"output.mp4", "captions.vtt", "preview.gif", "captions_greenscreen.mp4"} <= set(doc["files"])
    assert {name for _, name in downloaded} >= {"output.mp4", "captions.vtt", "preview.gif", "captions_greenscreen.mp4"}


def test_exports_create_errors_return_nonzero_and_json_stderr(monkeypatch, capsys):
    # 403 paid-plan gate for 60 fps on free plan
    _install_http_client(
        monkeypatch,
        lambda _r: httpx.Response(403, json={"detail": "60 fps export requires a paid plan"}),
    )
    rc = cli.main(["exports", "create", SRC_JOB_ID, "--preset", "portrait45", "--fps", "60", "--no-wait", "--json"])
    assert rc == cli_output.EXIT_AUTH
    cap = capsys.readouterr()
    assert cap.out == ""
    err = json.loads(cap.err)
    assert err["status"] == 403
    assert "paid plan" in err["message"]

    # 404 cross-tenant isolation
    _install_http_client(
        monkeypatch,
        lambda _r: httpx.Response(404, json={"detail": "job not found"}),
    )
    rc = cli.main(["exports", "create", SRC_JOB_ID, "--preset", "portrait45", "--no-wait", "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
    cap = capsys.readouterr()
    assert cap.out == ""
    assert json.loads(cap.err)["status"] == 404


def test_export_shortcut_accepts_portrait45_fps_gif_greenscreen(monkeypatch, capsys):
    captured_body: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{SRC_JOB_ID}/exports"
        captured_body.append(json.loads(request.content))
        return httpx.Response(202, json=QUEUED_EXPORT_JOB)

    _install_http_client(monkeypatch, handler)
    rc = cli.main(
        [
            "export",
            SRC_JOB_ID,
            "--preset",
            "portrait45",
            "--fps",
            "60",
            "--gif",
            "--greenscreen-captions",
            "--no-wait",
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == EXP_JOB_ID
    assert captured_body == [
        {
            "preset": "portrait45",
            "fps": 60,
            "include_gif": True,
            "include_greenscreen_captions": True,
            "chroma_hex": "#00FF00",
            "gif_width": 540,
            "gif_fps": 15,
            "gif_max_duration_ms": 15000,
        }
    ]


def test_exports_files_list_filter_download_and_404(monkeypatch, capsys, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v1/jobs/{EXP_JOB_ID}/files"
        return httpx.Response(200, json=FILES_RESPONSE)

    _install_http_client(monkeypatch, handler)

    # Full JSON listing
    rc = cli.main(["exports", "files", EXP_JOB_ID, "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["job_id"] == EXP_JOB_ID
    assert doc["expires_in"] == 3600
    assert set(doc["files"]) == set(FILES_RESPONSE["files"])

    # Filtered download
    def fake_download(self, url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"WEBVTT\n\n" if dest.name.endswith(".vtt") else b"GIF89a")
        return dest

    monkeypatch.setattr(Client, "download", fake_download)
    rc = cli.main(
        [
            "exports",
            "files",
            EXP_JOB_ID,
            "--name",
            "captions.vtt",
            "--name",
            "preview.gif",
            "--download",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(doc["downloaded"]) == {"captions.vtt", "preview.gif"}
    assert (tmp_path / "captions.vtt").read_text() == "WEBVTT\n\n"

    # Missing artifact name -> 404 exit code
    rc = cli.main(["exports", "files", EXP_JOB_ID, "--name", "nonexistent.mp4", "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
    assert capsys.readouterr().out == ""

    # Cross-tenant 404 from API
    _install_http_client(monkeypatch, lambda _r: httpx.Response(404, json={"detail": "job not found"}))
    rc = cli.main(["exports", "files", EXP_JOB_ID, "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
    cap = capsys.readouterr()
    assert cap.out == ""
    assert json.loads(cap.err)["status"] == 404


def test_exports_create_and_shortcut_with_1440p_and_2160p_resolution(monkeypatch, capsys):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{SRC_JOB_ID}/exports"
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(202, json={**QUEUED_EXPORT_JOB, "options": {"export_resolution": body.get("resolution")}})

    _install_http_client(monkeypatch, handler)

    rc = cli.main(
        [
            "exports",
            "create",
            SRC_JOB_ID,
            "--preset",
            "landscape",
            "--resolution",
            "2160p",
            "--fps",
            "60",
            "--no-wait",
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["options"]["export_resolution"] == "2160p"
    assert captured[-1]["preset"] == "landscape"
    assert captured[-1]["resolution"] == "2160p"
    assert captured[-1]["fps"] == 60

    # Shortcut `video-studio export` with --resolution 1440p
    rc = cli.main(
        [
            "export",
            SRC_JOB_ID,
            "--preset",
            "vertical",
            "--resolution",
            "1440p",
            "--no-wait",
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["options"]["export_resolution"] == "1440p"
    assert captured[-1]["resolution"] == "1440p"

    # 403 plan restriction for 2160p on pro plan -> non-zero exit + JSON stderr
    _install_http_client(
        monkeypatch,
        lambda _r: httpx.Response(
            403,
            json={"detail": "2160p export is not allowed on the 'pro' plan (plan allows up to 1440p)"},
        ),
    )
    rc = cli.main(
        ["exports", "create", SRC_JOB_ID, "--preset", "landscape", "--resolution", "2160p", "--no-wait", "--json"]
    )
    assert rc == cli_output.EXIT_AUTH
    cap = capsys.readouterr()
    assert cap.out == ""
    err = json.loads(cap.err)
    assert err["status"] == 403
    assert "2160p" in err["message"]


def test_exports_capabilities_json_human_quiet_and_error(monkeypatch, capsys):
    caps_payload = {
        "plan": "business",
        "max_export_resolution": "2160p",
        "allowed_resolutions": ["1080p", "1440p", "2160p"],
        "allowed_fps": [30, 60],
        "max_video_seconds": 1800,
        "max_upload_seconds": 2400,
        "monthly_render_seconds": 60000,
        "presets": {
            "vertical": {
                "1080p": {"width": 1080, "height": 1920, "allowed": True},
                "1440p": {"width": 1440, "height": 2560, "allowed": True},
                "2160p": {"width": 2160, "height": 3840, "allowed": True},
            },
            "landscape": {
                "1080p": {"width": 1920, "height": 1080, "allowed": True},
                "1440p": {"width": 2560, "height": 1440, "allowed": True},
                "2160p": {"width": 3840, "height": 2160, "allowed": True},
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/exports/capabilities"
        return httpx.Response(200, json=caps_payload)

    _install_http_client(monkeypatch, handler)

    # --json
    rc = cli.main(["exports", "capabilities", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == caps_payload
    assert len(captured.out.strip().splitlines()) == 1

    # Human table
    rc = cli.main(["exports", "capabilities"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "business" in out
    assert "2160p" in out
    assert "3840x2160" in out

    # --quiet
    rc = cli.main(["exports", "capabilities", "--quiet"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "2160p"

    # 401 unauthorized -> non-zero exit + JSON stderr
    _install_http_client(monkeypatch, lambda _r: httpx.Response(401, json={"detail": "unauthorized"}))
    rc = cli.main(["exports", "capabilities", "--json"])
    assert rc == cli_output.EXIT_AUTH
    cap = capsys.readouterr()
    assert cap.out == ""
    assert json.loads(cap.err)["status"] == 401
