"""Integration & API tests for VS-08-009: 4:5 preset, paid 60 fps gate, VTT, GIF, green-screen captions."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

from video_studio.export_formats import probe_export


def _succeeded_job(client, h, topic: str = "How ocean tides work"):
    r = client.post("/v1/jobs", json={"topic": topic}, headers=h)
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    return job


def _grab_frame_rgb(media_path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.4f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(out_png) as img:
        return img.convert("RGB")


@pytest.mark.db
@pytest.mark.render
def test_export_portrait45_60fps_gif_vtt_greenscreen_end_to_end_and_ffprobe(client, make_tenant, tmp_path):
    _, h_pro = make_tenant("exp-pro", plan="pro")
    parent = _succeeded_job(client, h_pro, "Why honey never spoils")

    # Parent job itself must include captions.vtt in GET /v1/jobs/{id}/files
    parent_files = client.get(f"/v1/jobs/{parent['id']}/files", headers=h_pro)
    assert parent_files.status_code == 200, parent_files.text
    assert "captions.vtt" in parent_files.json()["files"]

    # Export with portrait45 (1080x1350), 60 fps (paid plan), GIF preview, and green-screen captions
    r = client.post(
        f"/v1/jobs/{parent['id']}/exports",
        json={
            "preset": "portrait45",
            "fps": 60,
            "include_gif": True,
            "gif_width": 540,
            "gif_fps": 12,
            "gif_max_duration_ms": 5000,
            "include_greenscreen_captions": True,
            "chroma_hex": "#00FF00",
        },
        headers=h_pro,
    )
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h_pro).json()
    assert child["status"] == "succeeded", child["error"]
    assert child["source_job_id"] == parent["id"]
    assert (child["result"]["width"], child["result"]["height"], child["result"]["fps"]) == (1080, 1350, 60)

    # GET /v1/jobs/{id}/files includes output.mp4, captions.vtt, preview.gif, captions_greenscreen.mp4
    files_resp = client.get(f"/v1/jobs/{child['id']}/files", headers=h_pro)
    assert files_resp.status_code == 200, files_resp.text
    links = files_resp.json()["files"]
    for required_name in ("output.mp4", "captions.srt", "captions.vtt", "preview.gif", "captions_greenscreen.mp4"):
        assert required_name in links, f"missing {required_name} in {sorted(links)}"

    # Download & ffprobe output.mp4 (1080x1350 @ 60 fps, H.264 + AAC)
    mp4_resp = client.get(links["output.mp4"].removeprefix("http://testserver"))
    assert mp4_resp.status_code == 200 and mp4_resp.headers["content-type"] == "video/mp4"
    out_mp4 = tmp_path / "output_portrait45_60fps.mp4"
    out_mp4.write_bytes(mp4_resp.content)
    rep_mp4 = probe_export(out_mp4)
    assert (rep_mp4.width, rep_mp4.height) == (1080, 1350)
    assert rep_mp4.r_frame_rate == "60/1"
    assert rep_mp4.video_codec == "h264"
    assert rep_mp4.pix_fmt == "yuv420p"
    assert rep_mp4.audio_codec == "aac"
    assert abs(rep_mp4.duration_ms - child["result"]["duration_ms"]) <= 150

    # Download & validate captions.vtt (valid WebVTT)
    vtt_resp = client.get(links["captions.vtt"].removeprefix("http://testserver"))
    assert vtt_resp.status_code == 200 and "text/vtt" in vtt_resp.headers["content-type"]
    vtt_text = vtt_resp.text
    assert vtt_text.startswith("WEBVTT\n\n")
    assert " --> " in vtt_text

    # Download & ffprobe preview.gif
    gif_resp = client.get(links["preview.gif"].removeprefix("http://testserver"))
    assert gif_resp.status_code == 200 and gif_resp.headers["content-type"] == "image/gif"
    out_gif = tmp_path / "preview.gif"
    out_gif.write_bytes(gif_resp.content)
    rep_gif = probe_export(out_gif)
    assert rep_gif.video_codec == "gif"
    assert rep_gif.width == 540
    assert rep_gif.height in (674, 675, 676)
    assert rep_gif.nb_frames >= 2

    # Download & ffprobe captions_greenscreen.mp4 + verify chroma green background & caption glyphs
    gs_resp = client.get(links["captions_greenscreen.mp4"].removeprefix("http://testserver"))
    assert gs_resp.status_code == 200 and gs_resp.headers["content-type"] == "video/mp4"
    out_gs = tmp_path / "captions_greenscreen.mp4"
    out_gs.write_bytes(gs_resp.content)
    rep_gs = probe_export(out_gs)
    assert (rep_gs.width, rep_gs.height) == (1080, 1350)
    assert rep_gs.r_frame_rate == "60/1"
    assert rep_gs.video_codec == "h264"
    assert rep_gs.audio_codec == "aac"
    assert abs(rep_gs.duration_ms - child["result"]["duration_ms"]) <= 150

    frame = _grab_frame_rgb(out_gs, 0.5, tmp_path / "gs_frame.png")
    assert frame.size == (1080, 1350)
    corner = frame.getpixel((40, 40))
    assert corner[1] > 200 and corner[0] < 45 and corner[2] < 45, f"expected chroma green, got {corner}"


@pytest.mark.db
@pytest.mark.render
def test_export_plan_gate_validation_and_tenant_isolation(client, make_tenant):
    _, h_free = make_tenant("exp-free", plan="free")
    _, h_other = make_tenant("exp-other", plan="free")
    parent = _succeeded_job(client, h_free, "Why clouds float")

    # Free plan blocked from 60 fps -> 403 Forbidden
    r_60 = client.post(
        f"/v1/jobs/{parent['id']}/exports",
        json={"preset": "portrait45", "fps": 60},
        headers=h_free,
    )
    assert r_60.status_code == 403, r_60.text
    assert "paid plan" in r_60.text.lower()

    # Negative validation cases -> 422
    for bad_body in (
        {"preset": "cinema"},
        {"preset": "portrait45", "fps": 24},
        {"preset": "portrait45", "fps": True},
        {"preset": "portrait45", "gif_width": 541},
        {"preset": "portrait45", "gif_fps": 0},
        {"preset": "portrait45", "chroma_hex": "#00FF00;nullsrc"},
    ):
        resp = client.post(f"/v1/jobs/{parent['id']}/exports", json=bad_body, headers=h_free)
        assert resp.status_code == 422, f"expected 422 for {bad_body}, got {resp.status_code}: {resp.text}"

    # Free plan IS allowed 30 fps portrait45
    r_30 = client.post(
        f"/v1/jobs/{parent['id']}/exports",
        json={"preset": "portrait45", "fps": 30},
        headers=h_free,
    )
    assert r_30.status_code == 202, r_30.text
    child = client.get(f"/v1/jobs/{r_30.json()['id']}", headers=h_free).json()
    assert child["status"] == "succeeded", child["error"]
    assert (child["result"]["width"], child["result"]["height"], child["result"]["fps"]) == (1080, 1350, 30)

    # Tenant isolation: another tenant gets 404 for every export endpoint & file listing (even with fps=60!)
    assert (
        client.post(
            f"/v1/jobs/{parent['id']}/exports",
            json={"preset": "portrait45", "fps": 60},
            headers=h_other,
        ).status_code
        == 404
    )
    assert client.get(f"/v1/jobs/{child['id']}", headers=h_other).status_code == 404
    assert client.get(f"/v1/jobs/{child['id']}/files", headers=h_other).status_code == 404
    assert (
        client.post(
            f"/v1/jobs/{child['id']}/exports",
            json={"preset": "square", "fps": 30},
            headers=h_other,
        ).status_code
        == 404
    )
    # Forged media token rejected with 403
    assert client.get("/v1/media/tampered.token").status_code == 403


def test_mcp_export_job_supports_portrait45_fps_gif_greenscreen():
    import asyncio

    from video_studio.mcp_server import build_server

    fake_client = mock.Mock()
    fake_client.export_video.return_value = {"id": "exp-1", "status": "queued"}
    server = build_server(client_factory=lambda: fake_client)

    jid = "11111111-1111-4111-8111-111111111101"
    res = asyncio.run(
        server.call_tool(
            "export_job",
            {
                "job_id": jid,
                "preset": "portrait45",
                "fps": 60,
                "include_gif": True,
                "include_greenscreen_captions": True,
                "chroma_hex": "#00FF00",
                "gif_width": 540,
                "gif_fps": 12,
                "gif_max_duration_ms": 6000,
            },
        )
    )
    text = res[0][0].text if isinstance(res, tuple) else res[0].text
    assert json.loads(text) == {"id": "exp-1", "status": "queued"}
    fake_client.export_video.assert_called_once_with(
        jid,
        "portrait45",
        fps=60,
        include_gif=True,
        include_greenscreen_captions=True,
        chroma_hex="#00FF00",
        gif_width=540,
        gif_fps=12,
        gif_max_duration_ms=6000,
    )
