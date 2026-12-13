"""Tests for `video-studio tools list | show | run` (remote mocked HTTP + local in-process + Client methods)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError

SAMPLE_TOOL = {
    "name": "video-trim",
    "category": "video",
    "summary": "Trim a video to a time window.",
    "inputs": {"video": "video/*"},
    "params_schema": {
        "type": "object",
        "properties": {"start_s": {"type": "number"}, "duration_s": {"type": "number"}},
    },
    "license": "LGPL-2.1-or-later",
    "needs_consent": False,
    "needs_rights": False,
    "available": True,
    "unavailable_reason": "",
}

SAMPLE_JOB = {
    "id": "11111111-2222-4333-8444-555555555555",
    "topic": "tool:video-trim",
    "template": "bold",
    "kind": "tool_run",
    "status": "queued",
    "progress": 0.0,
    "result": None,
}

DONE_JOB = {
    **SAMPLE_JOB,
    "status": "succeeded",
    "progress": 1.0,
    "result": {"tool": "video-trim", "files": ["trimmed.mp4"], "data": {"output_duration_s": 1.0}, "assets": []},
}


def test_tools_list_remote_table_and_json(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(tools_list=[SAMPLE_TOOL]))
    assert cli.main(["tools", "list"]) == 0
    assert c.calls == [("tools_list", (), {"category": None})]
    assert "video-trim" in _out(console)
    capsys.readouterr()

    assert cli.main(["tools", "list", "--category", "video", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [SAMPLE_TOOL]


def test_tools_list_local_json(capsys):
    assert cli.main(["tools", "list", "--local", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    names = {r["name"] for r in rows}
    assert {"video-trim", "clip-merge", "speed-ramp", "frame-extract", "extract-audio", "video-diff"} <= names
    assert {"gif-studio", "green-screen", "safe-zone-check"}.isdisjoint(names)


def test_tools_show_remote_and_local_and_404(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(tool_info=SAMPLE_TOOL))
    assert cli.main(["tools", "show", "video-trim", "--json"]) == 0
    assert c.calls == [("tool_info", ("video-trim",), {})]
    assert json.loads(capsys.readouterr().out)["name"] == "video-trim"

    assert cli.main(["tools", "show", "video-trim", "--local", "--json"]) == 0
    local_info = json.loads(capsys.readouterr().out)
    assert local_info["name"] == "video-trim" and "params_schema" in local_info

    from video_studio import cli_output

    use_client(FakeClient(tool_info=ClientError("HTTP 404: unknown tool: nope", 404)))
    assert cli.main(["tools", "show", "nope"]) == cli_output.EXIT_NOT_FOUND
    assert "404" in capsys.readouterr().err


def test_tools_run_remote_upload_wait_download(use_client, tmp_path, capsys):  # noqa: F811
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake-mp4")
    out_file = tmp_path / "out.mp4"

    def _fake_download(url: str, dest: Path) -> Path:
        dest.write_bytes(b"trimmed-bytes")
        return dest

    fake = FakeClient(
        tool_info=SAMPLE_TOOL,
        upload={"id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "status": "ready"},
        run_tool=SAMPLE_JOB,
        wait_for_job=DONE_JOB,
    )
    fake.files = lambda _job_id: {"trimmed.mp4": "http://testserver/v1/tools/runs/1111/files/trimmed.mp4?token=abc"}
    fake.download = _fake_download
    c = use_client(fake)
    rc = cli.main(
        [
            "tools",
            "run",
            "video-trim",
            "--in",
            str(src),
            "--param",
            "start_s=0.5",
            "--param",
            "duration_s=1.0",
            "--wait",
            "-o",
            str(out_file),
            "--idempotency-key",
            "k1",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "succeeded"
    assert payload["downloaded"] == {"trimmed.mp4": str(out_file)}
    assert out_file.read_bytes() == b"trimmed-bytes"
    run_calls = [call for call in c.calls if call[0] == "run_tool"]
    assert run_calls[0][1] == (
        "video-trim",
        {"video": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"},
        {"start_s": 0.5, "duration_s": 1.0},
    )


def test_tools_run_remote_failed_job_exits_nonzero(use_client, capsys):  # noqa: F811
    use_client(
        FakeClient(
            run_tool=SAMPLE_JOB,
            wait_for_job={**SAMPLE_JOB, "status": "failed", "error": "boom"},
        )
    )
    rc = cli.main(
        [
            "tools",
            "run",
            "video-trim",
            "--in",
            "video=aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "--params",
            '{"start_s": 0, "duration_s": 1}',
            "--wait",
            "--json",
        ]
    )
    assert rc == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "boom" in out.err


def test_tools_run_local_in_process_real_ffmpeg(tmp_path, capsys):
    src = tmp_path / "src.mp4"
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x120:r=15:d=1.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    out_mp4 = tmp_path / "trimmed.mp4"
    rc = cli.main(
        [
            "tools",
            "run",
            "video-trim",
            "--in",
            str(src),
            "--param",
            "start_s=0.2",
            "--param",
            "duration_s=0.6",
            "--local",
            "-o",
            str(out_mp4),
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["tool"] == "video-trim"
    assert doc["mode"] == "local"
    assert out_mp4.is_file() and out_mp4.stat().st_size > 0


def test_client_tools_http_methods():
    seen: list[tuple[str, str, str, bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.url.query.decode(), req.content))
        if req.method == "GET" and req.url.path == "/v1/tools":
            return httpx.Response(200, json=[SAMPLE_TOOL])
        if req.method == "GET" and req.url.path == "/v1/tools/video-trim":
            return httpx.Response(200, json=SAMPLE_TOOL)
        if req.method == "POST" and req.url.path == "/v1/tools/video-trim/runs":
            assert req.headers.get("Idempotency-Key") == "idem-1"
            return httpx.Response(202, json=SAMPLE_JOB)
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig("http://testserver", "vs_test"), http=http)
    assert c.tools_list(category="video") == [SAMPLE_TOOL]
    assert c.tool_info("video-trim") == SAMPLE_TOOL
    assert c.run_tool("video-trim", {"video": "u1"}, {"duration_s": 1}, idempotency_key="idem-1") == SAMPLE_JOB
    assert seen[0][:3] == ("GET", "/v1/tools", "category=video")
    assert seen[1][:2] == ("GET", "/v1/tools/video-trim")
    assert seen[2][:2] == ("POST", "/v1/tools/video-trim/runs")
    assert json.loads(seen[2][3]) == {"inputs": {"video": "u1"}, "params": {"duration_s": 1}}


def test_tools_list_and_zero_input_sfx_local_json(tmp_path, capsys):
    rc = cli.main(["tools", "list", "--local", "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    names = {row["name"] for row in rows}
    for expected in (
        "video-trim",
        "social-resize",
        "bg-remove-image",
        "noise-remove",
        "transcribe",
        "sfx-generate",
        "beat-analyze",
        "bg-extend",
        "talking-photo",
    ):
        assert expected in names

    out_wav = tmp_path / "whoosh.wav"
    rc = cli.main(
        [
            "tools",
            "run",
            "sfx-generate",
            "--param",
            "preset=whoosh",
            "--param",
            "duration_s=0.2",
            "--local",
            "-o",
            str(out_wav),
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["tool"] == "sfx-generate"
    assert doc["data"]["backend"] == "procedural"
    assert out_wav.is_file() and out_wav.stat().st_size > 100
