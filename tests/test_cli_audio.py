"""Unit tests for `video-studio audio ...` CLI commands and `Client.audio_polish_*` HTTP methods."""

# ruff: noqa: F811

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import FakeClient, console, use_client  # noqa: F401
from video_studio import cli
from video_studio.client import Client, ClientConfig, ClientError

CAPS_RESPONSE = {
    "ffmpeg": True,
    "ffprobe": True,
    "loudnorm": {"available": True, "default_target_lufs": -14.0, "default_tolerance_lu": 1.0},
    "waveform": {"available": True, "modes": ["cline", "line", "p2p", "point"]},
    "denoise_backends": {
        "rnnoise": {"available": False, "license": "BSD-3-Clause", "process_isolated": True, "detail": "no model"},
        "deepfilternet": {
            "available": False,
            "license": "MIT OR Apache-2.0",
            "process_isolated": True,
            "detail": "not installed",
        },
        "fft": {"available": True, "license": "LGPL-2.1-or-later", "process_isolated": True, "detail": "ffmpeg afftdn"},
    },
}

MEASURE_RESPONSE = {
    "source_kind": "upload",
    "source_id": "11111111-1111-4111-8111-111111111111",
    "filename": "voice.wav",
    "loudness": {
        "input_i_lufs": -24.5,
        "input_true_peak_dbtp": -6.2,
        "input_lra_lu": 3.4,
        "is_silent": False,
        "target_lufs": -14.0,
        "tolerance_lu": 1.0,
        "within_tolerance": False,
    },
}

QUEUED_JOB = {
    "id": "22222222-2222-4222-8222-222222222222",
    "status": "queued",
    "topic": "audio-polish:normalize:-14LUFS",
    "result": None,
}

DONE_JOB = {
    "id": "22222222-2222-4222-8222-222222222222",
    "status": "succeeded",
    "topic": "audio-polish:waveform:1080x1920",
    "result": {
        "file": "output.mp4",
        "files": ["output.mp4", "verify.json"],
        "loudnorm": {
            "target_lufs": -14.0,
            "tolerance_lu": 1.0,
            "measured_input_i_lufs": -24.5,
            "measured_output_i_lufs": -14.05,
            "output_true_peak_dbtp": -1.7,
            "output_lra_lu": 2.1,
            "is_silent": False,
            "within_tolerance": True,
        },
    },
}

VERIFY_RESPONSE = {
    "kind": "audio_polish_waveform",
    "file": "output.mp4",
    "loudnorm": DONE_JOB["result"]["loudnorm"],
}


def test_audio_help_is_whop_style(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["audio", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio audio —" in out
    for sub in ("capabilities", "measure", "normalize", "denoise", "waveform", "verify", "download"):
        assert sub in out


def test_audio_capabilities_json_and_human(console, use_client, capsys):
    c = use_client(FakeClient(audio_polish_capabilities=CAPS_RESPONSE))
    assert cli.main(["audio", "capabilities", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == CAPS_RESPONSE
    assert c.calls == [("audio_polish_capabilities", (), {})]

    assert cli.main(["audio", "capabilities"]) == 0


def test_audio_measure_positive_and_negative(console, use_client, capsys):
    uid = "11111111-1111-4111-8111-111111111111"
    c = use_client(FakeClient(audio_polish_measure=MEASURE_RESPONSE))
    assert cli.main(["audio", "measure", "--upload-id", uid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == MEASURE_RESPONSE
    assert c.calls[0][0] == "audio_polish_measure"
    assert c.calls[0][2]["upload_id"] == uid

    # Negative: neither --upload-id nor --job-id
    rc = cli.main(["audio", "measure", "--json"])
    assert rc != 0
    assert "error" in json.loads(capsys.readouterr().err)

    # Negative: both --upload-id and --job-id
    rc2 = cli.main(["audio", "measure", "--upload-id", uid, "--job-id", uid, "--json"])
    assert rc2 != 0


def test_audio_normalize_json_and_wait_download(console, use_client, capsys, tmp_path: Path):
    uid = "11111111-1111-4111-8111-111111111111"
    dest = tmp_path / "norm.mp4"

    def _fake_dl(job_id: str, filename: str, target: Path) -> Path:
        target.write_bytes(b"fake-mp4")
        return target

    c = use_client(
        FakeClient(
            audio_polish_normalize=QUEUED_JOB,
            get_job=DONE_JOB,
        )
    )
    c.audio_polish_download_file = _fake_dl
    assert (
        cli.main(
            [
                "--idempotency-key",
                "idem-norm-1",
                "audio",
                "normalize",
                "--upload-id",
                uid,
                "--target-lufs",
                "-14.0",
                "--download",
                str(dest),
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "succeeded"
    assert payload["downloaded_to"] == str(dest)
    assert dest.read_bytes() == b"fake-mp4"
    assert c.calls[0][2]["idempotency_key"] == "idem-norm-1"


def test_audio_denoise_options_and_error(console, use_client, capsys):
    uid = "11111111-1111-4111-8111-111111111111"
    c = use_client(FakeClient(audio_polish_denoise=QUEUED_JOB))
    assert (
        cli.main(
            [
                "audio",
                "denoise",
                "--upload-id",
                uid,
                "--backend",
                "rnnoise",
                "--mix",
                "0.8",
                "--no-normalize",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == QUEUED_JOB["id"]
    kwargs = c.calls[0][2]
    assert kwargs["backend"] == "rnnoise"
    assert kwargs["mix"] == 0.8
    assert kwargs["normalize"] is False

    # Server 503 returns semantic non-zero exit code (8)
    use_client(FakeClient(audio_polish_denoise=ClientError("HTTP 503: rnnoise unavailable", status=503)))
    rc = cli.main(["audio", "denoise", "--upload-id", uid, "--backend", "rnnoise", "--json"])
    assert rc == 8
    err = json.loads(capsys.readouterr().err)
    assert err["status"] == 503


def test_audio_waveform_with_and_without_overlay(console, use_client, capsys):
    uid = "11111111-1111-4111-8111-111111111111"
    c = use_client(FakeClient(audio_polish_waveform=QUEUED_JOB))
    assert (
        cli.main(
            [
                "audio",
                "waveform",
                uid,
                "--background-hex",
                "#112233",
                "--wf-color",
                "#38BDF8",
                "--wf-position",
                "center",
                "--denoise",
                "--denoise-backend",
                "fft",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == QUEUED_JOB["id"]
    kwargs = c.calls[0][2]
    assert kwargs["waveform_enabled"] is True
    assert kwargs["waveform"]["position"] == "center"
    assert kwargs["denoise"] is True

    # With --no-waveform
    assert cli.main(["audio", "waveform", uid, "--no-waveform", "--json"]) == 0
    capsys.readouterr()
    assert c.calls[1][2]["waveform_enabled"] is False
    assert c.calls[1][2]["waveform"] is None


def test_audio_verify_and_download_including_404_and_overwrite_guard(console, use_client, capsys, tmp_path: Path):
    jid = "22222222-2222-4222-8222-222222222222"
    use_client(FakeClient(audio_polish_verify=VERIFY_RESPONSE))
    assert cli.main(["audio", "verify", jid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["loudnorm"]["within_tolerance"] is True

    use_client(FakeClient(audio_polish_verify=ClientError("HTTP 404: job not found", status=404)))
    assert cli.main(["audio", "verify", jid, "--json"]) == 4
    assert json.loads(capsys.readouterr().err)["status"] == 404

    dest = tmp_path / "existing.mp4"
    dest.write_bytes(b"old")
    c_dl = use_client(FakeClient())
    c_dl.audio_polish_download_file = lambda _j, _f, target: (target.write_bytes(b"new-bytes"), target)[1]
    # Without --yes refuses to overwrite existing file
    assert cli.main(["audio", "download", jid, "output.mp4", "-o", str(dest), "--json"]) != 0
    capsys.readouterr()
    assert dest.read_bytes() == b"old"

    # With --yes overwrites cleanly
    assert cli.main(["audio", "download", jid, "output.mp4", "-o", str(dest), "--yes", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["size_bytes"] == 9
    assert dest.read_bytes() == b"new-bytes"


def test_client_audio_polish_http_methods(tmp_path: Path):
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(200, json=CAPS_RESPONSE)
        if request.url.path.endswith("/measure"):
            return httpx.Response(200, json=MEASURE_RESPONSE)
        if request.url.path.endswith(("/normalize", "/denoise", "/waveform")):
            return httpx.Response(202, json=QUEUED_JOB)
        if request.url.path.endswith("/verify"):
            return httpx.Response(200, json=VERIFY_RESPONSE)
        if "/files/" in request.url.path:
            return httpx.Response(200, content=b"RIFF-audio")
        return httpx.Response(404, json={"detail": "not found"})

    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig("http://api.test", "k"), http=http)
    uid = "11111111-1111-4111-8111-111111111111"
    jid = "22222222-2222-4222-8222-222222222222"

    assert c.audio_polish_capabilities()["ffmpeg"] is True
    assert c.audio_polish_measure(upload_id=uid)["source_id"] == uid
    assert c.audio_polish_normalize(upload_id=uid, idempotency_key="k1")["id"] == jid
    assert c.audio_polish_denoise(upload_id=uid, backend="fft")["id"] == jid
    assert c.audio_polish_waveform(uid, waveform_enabled=True)["id"] == jid
    assert c.audio_polish_verify(jid)["loudnorm"]["within_tolerance"] is True
    out = c.audio_polish_download_file(jid, "output.wav", tmp_path / "dl.wav")
    assert out.read_bytes() == b"RIFF-audio"
    assert [p for _, p, _ in seen] == [
        "/v1/audio-polish/capabilities",
        "/v1/audio-polish/measure",
        "/v1/audio-polish/normalize",
        "/v1/audio-polish/denoise",
        "/v1/audio-polish/waveform",
        f"/v1/audio-polish/jobs/{jid}/verify",
        f"/v1/audio-polish/jobs/{jid}/files/output.wav",
    ]
