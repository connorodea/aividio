"""Tests for `video-studio reframe status | create | list | show | verify | download` and Client reframe methods."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig, ClientError

SAMPLE_STATUS = {
    "available": True,
    "ffmpeg": True,
    "ffprobe": True,
    "default_detector": "mediapipe",
    "default_output_resolution": [1080, 1920],
    "default_fps": 30,
    "detectors": {
        "mediapipe": {"available": True, "license": "Apache-2.0", "detail": "available"},
        "builtin": {"available": True, "license": "internal", "detail": "built-in detector"},
    },
}

JOB_ID = "11111111-2222-4333-8444-555555555555"
UPLOAD_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

SAMPLE_REFRAME_META = {
    "mode": "face_tracked",
    "fallback_center_crop": False,
    "fallback_reason": None,
    "detector": "mediapipe",
    "sampled_frames": 72,
    "faces_detected_frames": 72,
    "speaker_in_frame_ratio": 0.9444,
    "source_resolution": [1920, 1080],
    "output_resolution": [1080, 1920],
    "keyframe_count": 72,
    "crop_x_min": 207,
    "crop_x_max": 2127,
}

QUEUED_JOB = {
    "id": JOB_ID,
    "topic": "reframe:clip.mp4",
    "template": "bold",
    "kind": "auto_reframe",
    "status": "queued",
    "stage": None,
    "progress": 0.0,
    "result": None,
    "created_at": "2026-12-13T10:00:00Z",
}

DONE_JOB = {
    **QUEUED_JOB,
    "status": "succeeded",
    "stage": "verify",
    "progress": 1.0,
    "result": {"kind": "auto_reframe", "files": ["output.mp4", "verify.json"], "reframe": SAMPLE_REFRAME_META},
    "reframe": SAMPLE_REFRAME_META,
    "verify": {"reframe": SAMPLE_REFRAME_META},
    "files": {
        "output.mp4": "http://testserver/v1/media/tok-mp4",
        "verify.json": "http://testserver/v1/media/tok-verify",
    },
}


def test_reframe_status_table_and_json(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(reframe_status=SAMPLE_STATUS))
    assert cli.main(["reframe", "status"]) == 0
    assert c.calls == [("reframe_status", (), {})]
    assert "mediapipe" in _out(console)
    capsys.readouterr()

    assert cli.main(["reframe", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SAMPLE_STATUS


def test_reframe_create_upload_wait_download_and_validation(use_client, tmp_path, capsys):  # noqa: F811
    # Missing source -> error
    use_client(FakeClient())
    assert cli.main(["reframe", "create", "--json"]) != 0
    capsys.readouterr()

    # Both --upload-id and --job-id -> error
    assert cli.main(["reframe", "create", "--upload-id", UPLOAD_ID, "--job-id", JOB_ID, "--json"]) != 0
    capsys.readouterr()

    # --upload-id without wait
    c = use_client(FakeClient(create_reframe=QUEUED_JOB))
    assert (
        cli.main(
            [
                "reframe",
                "create",
                "--upload-id",
                UPLOAD_ID,
                "--detector",
                "builtin",
                "--idempotency-key",
                "k-1",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == JOB_ID
    assert c.calls[0][0] == "create_reframe"
    assert c.calls[0][2]["source_upload_id"] == UPLOAD_ID
    assert c.calls[0][2]["detector"] == "builtin"
    assert c.calls[0][2]["idempotency_key"] == "k-1"

    # --file uploads via HTTP, waits, and downloads output.mp4
    src = tmp_path / "landscape.mp4"
    src.write_bytes(b"mp4-src")
    out_mp4 = tmp_path / "vertical.mp4"

    def _fake_dl(job_id: str, filename: str, dest: Path) -> Path:
        dest.write_bytes(b"mp4-reframed")
        return dest

    fake = FakeClient(
        upload={"id": UPLOAD_ID, "status": "ready"},
        create_reframe=QUEUED_JOB,
        wait_for_job=DONE_JOB,
        get_reframe=DONE_JOB,
    )
    fake.download_reframe_file = _fake_dl
    use_client(fake)
    assert cli.main(["reframe", "create", "--file", str(src), "--download", str(out_mp4), "--yes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "succeeded"
    assert payload["downloaded_to"] == str(out_mp4)
    assert out_mp4.read_bytes() == b"mp4-reframed"


def test_reframe_list_show_verify_download_and_errors(use_client, console, tmp_path, capsys):  # noqa: F811
    c = use_client(FakeClient(list_reframes=[DONE_JOB]))
    assert cli.main(["reframe", "list", "--limit", "10"]) == 0
    assert c.calls == [("list_reframes", (), {"limit": 10, "before": None})]
    assert "face_tracked" in _out(console)
    capsys.readouterr()

    assert cli.main(["reframe", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == JOB_ID

    use_client(FakeClient(get_reframe=DONE_JOB))
    assert cli.main(["reframe", "show", JOB_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reframe"]["mode"] == "face_tracked"

    use_client(FakeClient(get_reframe_verify={"reframe": SAMPLE_REFRAME_META}))
    assert cli.main(["reframe", "verify", JOB_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reframe"]["speaker_in_frame_ratio"] == 0.9444

    # 404 -> EXIT_NOT_FOUND
    use_client(FakeClient(get_reframe=ClientError("HTTP 404: reframe job not found", 404)))
    assert cli.main(["reframe", "show", JOB_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    err_json = json.loads(capsys.readouterr().err)
    assert err_json["status"] == 404

    # Download + non-TTY overwrite guard without --yes
    dest = tmp_path / "out.mp4"
    dest.write_bytes(b"existing")
    fake = FakeClient()
    fake.download_reframe_file = lambda jid, fn, path: (path.write_bytes(b"new-bytes"), path)[1]
    use_client(fake)
    assert cli.main(["reframe", "download", JOB_ID, "-o", str(dest), "--json"]) != 0
    capsys.readouterr()

    assert cli.main(["reframe", "download", JOB_ID, "-o", str(dest), "--yes", "--json"]) == 0
    dl_out = json.loads(capsys.readouterr().out)
    assert dl_out["bytes"] == 9
    assert dest.read_bytes() == b"new-bytes"


def test_reframe_whop_help(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["reframe", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio reframe —" in out
    for sub in ("status", "create", "list", "show", "verify", "download"):
        assert f"  {sub}" in out


def test_client_reframe_http_methods(tmp_path):
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, str(request.url), body))
        path = request.url.path
        if request.method == "GET" and path == "/v1/reframe/status":
            return httpx.Response(200, json=SAMPLE_STATUS)
        if request.method == "POST" and path == "/v1/reframe":
            assert request.headers.get("Idempotency-Key") == "idem-1"
            return httpx.Response(202, json=QUEUED_JOB)
        if request.method == "GET" and path == "/v1/reframe":
            return httpx.Response(200, json=[DONE_JOB])
        if request.method == "GET" and path == f"/v1/reframe/{JOB_ID}":
            return httpx.Response(200, json=DONE_JOB)
        if request.method == "GET" and path == f"/v1/reframe/{JOB_ID}/verify":
            return httpx.Response(200, json={"reframe": SAMPLE_REFRAME_META})
        if request.method == "GET" and path == f"/v1/reframe/{JOB_ID}/files/output.mp4":
            return httpx.Response(200, content=b"mp4-payload")
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig("http://testserver", "sk_test"), http=http)

    assert c.reframe_status()["available"] is True
    assert c.create_reframe(source_upload_id=UPLOAD_ID, idempotency_key="idem-1")["id"] == JOB_ID
    assert c.list_reframes(limit=5)[0]["id"] == JOB_ID
    assert c.get_reframe(JOB_ID, wait_s=5)["status"] == "succeeded"
    assert c.get_reframe_verify(JOB_ID)["reframe"]["mode"] == "face_tracked"
    out = c.download_reframe_file(JOB_ID, "output.mp4", tmp_path / "dl.mp4")
    assert out.read_bytes() == b"mp4-payload"
    assert len(seen) == 6
