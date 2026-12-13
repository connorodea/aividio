"""Integration tests for `/v1/audio-polish/*` HTTP API, worker execution, real media, and 404 tenant isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image

from tests.test_audio_polish import _ffprobe_json, _write_noisy_speech_wav, _write_speech_like_wav


def _upload_file(client, headers: dict[str, str], src: Path) -> str:
    data = src.read_bytes()
    r = client.post("/v1/uploads", headers=headers, json={"filename": src.name, "size_bytes": len(data)})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    p = client.patch(f"/v1/uploads/{uid}", headers={**headers, "Upload-Offset": "0"}, content=data)
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/uploads/{uid}/complete", headers=headers)
    assert c.status_code == 200 and c.json()["status"] == "ready", c.text
    return uid


@pytest.mark.db
def test_audio_polish_capabilities_auth(client, make_tenant):
    assert client.get("/v1/audio-polish/capabilities").status_code == 401
    _, headers = make_tenant("ap-caps")
    r = client.get("/v1/audio-polish/capabilities", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ffmpeg"] is True
    assert body["loudnorm"]["default_target_lufs"] == -14.0
    assert body["loudnorm"]["default_tolerance_lu"] == 1.0
    assert body["denoise_backends"]["rnnoise"]["license"] == "BSD-3-Clause"
    assert body["denoise_backends"]["deepfilternet"]["license"] == "MIT OR Apache-2.0"


@pytest.mark.db
def test_audio_polish_measure_normalize_denoise_and_tenant_isolation(client, make_tenant, tmp_path: Path):
    _, h1 = make_tenant("ap-tenant-1")
    _, h2 = make_tenant("ap-tenant-2")

    quiet_wav = _write_speech_like_wav(tmp_path / "quiet.wav", duration_s=4.5, peak_amplitude=0.07)
    noisy_wav = _write_noisy_speech_wav(tmp_path / "noisy.wav", duration_s=4.4)
    uid_quiet = _upload_file(client, h1, quiet_wav)
    uid_noisy = _upload_file(client, h1, noisy_wav)

    # Validation negatives (neither or both upload_id/job_id) -> 422
    assert client.post("/v1/audio-polish/measure", headers=h1, json={}).status_code == 422
    assert (
        client.post(
            "/v1/audio-polish/measure",
            headers=h1,
            json={"upload_id": uid_quiet, "job_id": str(uuid.uuid4())},
        ).status_code
        == 422
    )

    # Tenant 2 gets strict 404 for Tenant 1's upload on every endpoint
    assert client.post("/v1/audio-polish/measure", headers=h2, json={"upload_id": uid_quiet}).status_code == 404
    assert client.post("/v1/audio-polish/normalize", headers=h2, json={"upload_id": uid_quiet}).status_code == 404
    assert client.post("/v1/audio-polish/denoise", headers=h2, json={"upload_id": uid_noisy}).status_code == 404
    assert client.post("/v1/audio-polish/waveform", headers=h2, json={"upload_id": uid_quiet}).status_code == 404

    # Measure quiet upload -> well below -14 LUFS
    r_meas = client.post("/v1/audio-polish/measure", headers=h1, json={"upload_id": uid_quiet})
    assert r_meas.status_code == 200, r_meas.text
    meas = r_meas.json()["loudness"]
    assert meas["input_i_lufs"] < -22.0
    assert meas["within_tolerance"] is False

    # Normalize upload with idempotency key (eager worker executes inline)
    r_norm = client.post(
        "/v1/audio-polish/normalize",
        headers={**h1, "Idempotency-Key": "ap-norm-1"},
        json={"upload_id": uid_quiet, "target_lufs": -14.0, "tolerance_lu": 1.0},
    )
    assert r_norm.status_code == 202, r_norm.text
    norm_job_id = r_norm.json()["id"]

    # Idempotency replay returns same job
    r_replay = client.post(
        "/v1/audio-polish/normalize",
        headers={**h1, "Idempotency-Key": "ap-norm-1"},
        json={"upload_id": uid_quiet, "target_lufs": -14.0, "tolerance_lu": 1.0},
    )
    assert r_replay.status_code == 202
    assert r_replay.json()["id"] == norm_job_id

    r_job = client.get(f"/v1/jobs/{norm_job_id}", headers=h1)
    assert r_job.status_code == 200
    assert r_job.json()["status"] == "succeeded", r_job.text
    ln = r_job.json()["result"]["loudnorm"]
    assert ln["within_tolerance"] is True
    assert -15.0 <= ln["measured_output_i_lufs"] <= -13.0

    # Verify endpoint returns verify.json with loudnorm; Tenant 2 gets 404
    r_ver = client.get(f"/v1/audio-polish/jobs/{norm_job_id}/verify", headers=h1)
    assert r_ver.status_code == 200, r_ver.text
    assert r_ver.json()["loudnorm"]["within_tolerance"] is True
    assert -15.0 <= r_ver.json()["loudnorm"]["measured_output_i_lufs"] <= -13.0
    assert client.get(f"/v1/audio-polish/jobs/{norm_job_id}/verify", headers=h2).status_code == 404

    # Measure by finished job_id (Tenant 1 succeeds, Tenant 2 gets 404)
    r_meas_job = client.post("/v1/audio-polish/measure", headers=h1, json={"job_id": norm_job_id})
    assert r_meas_job.status_code == 200, r_meas_job.text
    assert r_meas_job.json()["loudness"]["within_tolerance"] is True
    assert client.post("/v1/audio-polish/measure", headers=h2, json={"job_id": norm_job_id}).status_code == 404

    # Download normalized WAV; Tenant 2 and traversal get 404
    r_dl = client.get(f"/v1/audio-polish/jobs/{norm_job_id}/files/output.wav", headers=h1)
    assert r_dl.status_code == 200 and len(r_dl.content) > 1000
    assert client.get(f"/v1/audio-polish/jobs/{norm_job_id}/files/output.wav", headers=h2).status_code == 404
    assert client.get(f"/v1/audio-polish/jobs/{norm_job_id}/files/nonexistent.wav", headers=h1).status_code == 404

    # Signed download links via /v1/jobs/{id}/files also expose output.wav
    r_files = client.get(f"/v1/jobs/{norm_job_id}/files", headers=h1)
    assert r_files.status_code == 200
    assert "output.wav" in r_files.json()["files"]

    # Denoise noisy upload (process-isolated + normalized to -14 LUFS)
    r_dn = client.post(
        "/v1/audio-polish/denoise",
        headers=h1,
        json={"upload_id": uid_noisy, "backend": "fft", "normalize": True},
    )
    assert r_dn.status_code == 202, r_dn.text
    dn_job_id = r_dn.json()["id"]
    dn_job = client.get(f"/v1/jobs/{dn_job_id}", headers=h1).json()
    assert dn_job["status"] == "succeeded", dn_job
    assert dn_job["result"]["denoise"]["backend_used"] == "fft"
    assert dn_job["result"]["denoise"]["process_isolated"] is True
    assert dn_job["result"]["loudnorm"]["within_tolerance"] is True


@pytest.mark.db
def test_audio_polish_denoise_unavailable_backends_return_503(client, make_tenant, tmp_path: Path, monkeypatch):
    from video_studio import audio_polish

    _, h1 = make_tenant("ap-unavail")
    wav = _write_speech_like_wav(tmp_path / "src.wav", duration_s=4.0)
    uid = _upload_file(client, h1, wav)

    monkeypatch.delenv("VS_RNNOISE_MODEL", raising=False)
    monkeypatch.setattr(audio_polish, "deepfilternet_available", lambda: (False, "not installed"))

    r_rn = client.post("/v1/audio-polish/denoise", headers=h1, json={"upload_id": uid, "backend": "rnnoise"})
    assert r_rn.status_code == 503
    r_df = client.post("/v1/audio-polish/denoise", headers=h1, json={"upload_id": uid, "backend": "deepfilternet"})
    assert r_df.status_code == 503


@pytest.mark.db
def test_audio_polish_waveform_e2e_playable_mp4_ffprobe_and_tenant_isolation(client, make_tenant, tmp_path: Path):
    _, h1 = make_tenant("ap-wf-1")
    _, h2 = make_tenant("ap-wf-2")

    wav = _write_speech_like_wav(tmp_path / "podcast.wav", duration_s=4.5, peak_amplitude=0.07)
    uid_audio = _upload_file(client, h1, wav)

    # Tenant 2 uploads an image; Tenant 1 must get 404 when trying to use Tenant 2's background image
    bg_png = tmp_path / "bg.png"
    Image.new("RGB", (540, 960), (20, 28, 48)).save(bg_png, format="PNG")
    uid_bg_other = _upload_file(client, h2, bg_png)
    r_cross_bg = client.post(
        "/v1/audio-polish/waveform",
        headers=h1,
        json={"upload_id": uid_audio, "background_upload_id": uid_bg_other},
    )
    assert r_cross_bg.status_code == 404

    # Invalid hex / odd dimensions / oversized waveform -> 422
    assert (
        client.post(
            "/v1/audio-polish/waveform",
            headers=h1,
            json={"upload_id": uid_audio, "background_hex": "not-a-hex"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/audio-polish/waveform",
            headers=h1,
            json={"upload_id": uid_audio, "video_width": 1081},
        ).status_code
        == 422
    )

    # Queue real 1080x1920 waveform render with denoise + -14 LUFS normalization
    r_wf = client.post(
        "/v1/audio-polish/waveform",
        headers=h1,
        json={
            "upload_id": uid_audio,
            "background_hex": "#0B1020",
            "video_width": 1080,
            "video_height": 1920,
            "waveform_enabled": True,
            "waveform": {
                "width": 960,
                "height": 220,
                "mode": "cline",
                "color_hex": "#38BDF8",
                "opacity": 0.9,
                "position": "bottom",
                "margin_y": 260,
                "fps": 30,
            },
            "normalize": True,
            "denoise": True,
            "denoise_backend": "fft",
        },
    )
    assert r_wf.status_code == 202, r_wf.text
    wf_job_id = r_wf.json()["id"]

    job_data = client.get(f"/v1/jobs/{wf_job_id}", headers=h1).json()
    assert job_data["status"] == "succeeded", job_data
    assert job_data["result"]["waveform_enabled"] is True
    assert job_data["result"]["loudnorm"]["within_tolerance"] is True

    # Download MP4 and verify with ffprobe + verify.json
    r_mp4 = client.get(f"/v1/audio-polish/jobs/{wf_job_id}/files/output.mp4", headers=h1)
    assert r_mp4.status_code == 200
    assert client.get(f"/v1/audio-polish/jobs/{wf_job_id}/files/output.mp4", headers=h2).status_code == 404

    mp4_path = tmp_path / "downloaded_waveform.mp4"
    mp4_path.write_bytes(r_mp4.content)
    probe = _ffprobe_json(mp4_path)
    streams = {s["codec_type"]: s for s in probe["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert streams["video"]["width"] == 1080
    assert streams["video"]["height"] == 1920
    assert streams["audio"]["codec_name"] == "aac"
    assert abs(float(probe["format"]["duration"]) - 4.5) <= 0.15

    r_ver = client.get(f"/v1/audio-polish/jobs/{wf_job_id}/verify", headers=h1)
    assert r_ver.status_code == 200
    ver = r_ver.json()
    assert ver["loudnorm"]["within_tolerance"] is True
    assert -15.0 <= ver["loudnorm"]["measured_output_i_lufs"] <= -13.0
    assert ver["waveform_enabled"] is True

    # Verify bright cyan waveform pixels in downloaded MP4 mid-frame
    frame_png = tmp_path / "api_mid.png"
    subprocess.run(
        [
            shutil.which("ffmpeg") or "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-y",
            "-ss",
            "2.20",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(frame_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(frame_png) as img:
        rgb = img.convert("RGB")
        assert rgb.size == (1080, 1920)
        bg_px = rgb.getpixel((540, 200))
        wf_raw = rgb.crop((60, 1440, 1020, 1660)).tobytes()
        cyan_count = sum(
            1
            for i in range(0, len(wf_raw), 3)
            if wf_raw[i + 2] > 140 and wf_raw[i + 1] > 100 and (wf_raw[i + 2] - bg_px[2]) > 90
        )
        assert cyan_count >= 200, f"expected waveform pixels in API MP4, got {cyan_count}"

    # Verify optional waveform_enabled=False also succeeds
    r_no_wf = client.post(
        "/v1/audio-polish/waveform",
        headers=h1,
        json={"upload_id": uid_audio, "waveform_enabled": False, "normalize": True},
    )
    assert r_no_wf.status_code == 202, r_no_wf.text
    no_wf_job = client.get(f"/v1/jobs/{r_no_wf.json()['id']}", headers=h1).json()
    assert no_wf_job["status"] == "succeeded"
    assert no_wf_job["result"]["waveform_enabled"] is False
    assert no_wf_job["result"]["loudnorm"]["within_tolerance"] is True

    # Non-ready upload -> 409
    r_pending = client.post("/v1/uploads", headers=h1, json={"filename": "pending.wav", "size_bytes": 128})
    assert r_pending.status_code == 201
    pending_uid = r_pending.json()["id"]
    assert client.post("/v1/audio-polish/normalize", headers=h1, json={"upload_id": pending_uid}).status_code == 409

    # Download verify.json directly via /files/verify.json
    r_ver_file = client.get(f"/v1/audio-polish/jobs/{wf_job_id}/files/verify.json", headers=h1)
    assert r_ver_file.status_code == 200
    assert json.loads(r_ver_file.content)["loudnorm"]["within_tolerance"] is True


@pytest.mark.db
def test_audio_polish_mcp_tools_registered_and_callable(client, make_tenant):
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.client import Client, ClientConfig
    from video_studio.mcp_server import build_server

    _, headers = make_tenant("ap-mcp")

    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        client.headers.update(headers)
        return Client(cfg, http=client)

    server = build_server(factory)
    expected = {
        "audio_polish_capabilities",
        "audio_polish_measure",
        "audio_polish_normalize",
        "audio_polish_denoise",
        "audio_polish_waveform",
        "audio_polish_verify",
    }

    async def _run():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            listed = {t.name for t in (await session.list_tools()).tools}
            assert expected <= listed
            res = await session.call_tool("audio_polish_capabilities", {})
            assert not res.isError
            return json.loads(res.content[0].text)

    caps = anyio.run(_run)
    assert caps["ffmpeg"] is True
    assert caps["loudnorm"]["default_target_lufs"] == -14.0
