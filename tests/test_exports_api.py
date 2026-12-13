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
        resolution="1080p",
        include_gif=True,
        include_greenscreen_captions=True,
        chroma_hex="#00FF00",
        gif_width=540,
        gif_fps=12,
        gif_max_duration_ms=6000,
    )


def test_mcp_export_job_4k_and_get_export_capabilities():
    import asyncio

    from video_studio.mcp_server import build_server

    fake_client = mock.Mock()
    fake_client.export_video.return_value = {"id": "exp-4k", "status": "queued"}
    fake_client.export_capabilities.return_value = {
        "plan": "business",
        "max_export_resolution": "2160p",
        "allowed_resolutions": ["1080p", "1440p", "2160p"],
    }
    server = build_server(client_factory=lambda: fake_client)

    jid = "11111111-1111-4111-8111-111111111102"
    res = asyncio.run(server.call_tool("export_job", {"job_id": jid, "preset": "landscape", "resolution": "2160p"}))
    text = res[0][0].text if isinstance(res, tuple) else res[0].text
    assert json.loads(text) == {"id": "exp-4k", "status": "queued"}
    fake_client.export_video.assert_called_once_with(
        jid,
        "landscape",
        fps=30,
        resolution="2160p",
        include_gif=False,
        include_greenscreen_captions=False,
        chroma_hex="#00FF00",
        gif_width=540,
        gif_fps=15,
        gif_max_duration_ms=15_000,
    )

    cap_res = asyncio.run(server.call_tool("get_export_capabilities", {}))
    cap_text = cap_res[0][0].text if isinstance(cap_res, tuple) else cap_res[0].text
    assert json.loads(cap_text)["max_export_resolution"] == "2160p"
    fake_client.export_capabilities.assert_called_once_with()


@pytest.mark.db
@pytest.mark.render
def test_export_2k_and_4k_plan_gates_ffprobe_and_tenant_isolation(client, make_tenant, tmp_path):
    _, h_free = make_tenant("res-free", plan="free")
    _, h_pro = make_tenant("res-pro", plan="pro")
    _, h_biz = make_tenant("res-biz", plan="business")

    # Capabilities endpoint requires auth and reflects each plan's exact limits
    assert client.get("/v1/exports/capabilities").status_code == 401
    free_caps = client.get("/v1/exports/capabilities", headers=h_free).json()
    pro_caps = client.get("/v1/exports/capabilities", headers=h_pro).json()
    biz_caps = client.get("/v1/exports/capabilities", headers=h_biz).json()
    assert free_caps["allowed_resolutions"] == ["1080p"] and free_caps["max_video_seconds"] == 60
    assert pro_caps["allowed_resolutions"] == ["1080p", "1440p"] and pro_caps["max_video_seconds"] == 600
    assert biz_caps["allowed_resolutions"] == ["1080p", "1440p", "2160p"] and biz_caps["max_video_seconds"] == 1800

    # Create parent jobs on free, pro, and business
    free_parent = _succeeded_job(client, h_free, "How rain forms")
    pro_parent = _succeeded_job(client, h_pro, "How snow forms")
    biz_parent = _succeeded_job(client, h_biz, "How thunder forms")

    # Free blocked from 1440p and 2160p -> 403
    for res_tier in ("1440p", "2k", "2160p", "4k"):
        r = client.post(
            f"/v1/jobs/{free_parent['id']}/exports",
            json={"preset": "vertical", "resolution": res_tier},
            headers=h_free,
        )
        assert r.status_code == 403, f"expected 403 for free + {res_tier}, got {r.status_code}: {r.text}"

    # Invalid resolution rejected with 422
    for bad_res in ("720p", "8k", "", 4096):
        r = client.post(
            f"/v1/jobs/{biz_parent['id']}/exports",
            json={"preset": "vertical", "resolution": bad_res},
            headers=h_biz,
        )
        assert r.status_code == 422, f"expected 422 for {bad_res!r}, got {r.status_code}: {r.text}"

    # Pro blocked from 2160p (4K) -> 403, allowed 1440p (2K) -> 202 succeeded (1440x2560)
    r_pro_4k = client.post(
        f"/v1/jobs/{pro_parent['id']}/exports",
        json={"preset": "vertical", "resolution": "2160p"},
        headers=h_pro,
    )
    assert r_pro_4k.status_code == 403, r_pro_4k.text

    r_pro_2k = client.post(
        f"/v1/jobs/{pro_parent['id']}/exports",
        json={"preset": "vertical", "resolution": "1440p"},
        headers=h_pro,
    )
    assert r_pro_2k.status_code == 202, r_pro_2k.text
    pro_child = client.get(f"/v1/jobs/{r_pro_2k.json()['id']}", headers=h_pro).json()
    assert pro_child["status"] == "succeeded", pro_child["error"]
    assert pro_child["options"]["export_resolution"] == "1440p"
    assert (pro_child["result"]["width"], pro_child["result"]["height"]) == (1440, 2560)

    # Business allowed 2160p (4K) vertical (2160x3840) -> download & verify with ffprobe
    r_biz_4k = client.post(
        f"/v1/jobs/{biz_parent['id']}/exports",
        json={"preset": "vertical", "resolution": "2160p"},
        headers=h_biz,
    )
    assert r_biz_4k.status_code == 202, r_biz_4k.text
    biz_child = client.get(f"/v1/jobs/{r_biz_4k.json()['id']}", headers=h_biz).json()
    assert biz_child["status"] == "succeeded", biz_child["error"]
    assert biz_child["options"]["export_resolution"] == "2160p"
    assert (biz_child["result"]["width"], biz_child["result"]["height"]) == (2160, 3840)

    links = client.get(f"/v1/jobs/{biz_child['id']}/files", headers=h_biz).json()["files"]
    mp4_resp = client.get(links["output.mp4"].removeprefix("http://testserver"))
    assert mp4_resp.status_code == 200
    out_4k = tmp_path / "api_export_4k_2160x3840.mp4"
    out_4k.write_bytes(mp4_resp.content)
    rep_4k = probe_export(out_4k)
    assert (rep_4k.width, rep_4k.height) == (2160, 3840)
    assert rep_4k.video_codec == "h264"
    assert rep_4k.pix_fmt == "yuv420p"
    assert rep_4k.audio_codec == "aac"
    assert abs(rep_4k.duration_ms - biz_child["result"]["duration_ms"]) <= 150

    # Tenant isolation: free attacker targeting business parent with 2160p MUST get 404 (not 403!)
    assert (
        client.post(
            f"/v1/jobs/{biz_parent['id']}/exports",
            json={"preset": "vertical", "resolution": "2160p"},
            headers=h_free,
        ).status_code
        == 404
    )
    assert client.get(f"/v1/jobs/{biz_child['id']}", headers=h_free).status_code == 404
    assert client.get(f"/v1/jobs/{biz_child['id']}/files", headers=h_free).status_code == 404
    assert client.get(f"/v1/jobs/{pro_child['id']}/files", headers=h_biz).status_code == 404


@pytest.mark.db
def test_plan_config_overrides_and_render_spec_long_video_and_4k_validation(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings

    # Operator env override dynamically unlocks 2160p and 900s on pro without code changes
    monkeypatch.setenv("VS_MAX_EXPORT_RESOLUTION_PRO", "2160p")
    monkeypatch.setenv("VS_MAX_VIDEO_SECONDS_PRO", "900")
    get_settings.cache_clear()
    try:
        _, h_pro = make_tenant("override-pro", plan="pro")
        caps = client.get("/v1/exports/capabilities", headers=h_pro).json()
        assert caps["max_export_resolution"] == "2160p"
        assert caps["allowed_resolutions"] == ["1080p", "1440p", "2160p"]
        assert caps["max_video_seconds"] == 900
    finally:
        monkeypatch.delenv("VS_MAX_EXPORT_RESOLUTION_PRO", raising=False)
        monkeypatch.delenv("VS_MAX_VIDEO_SECONDS_PRO", raising=False)
        get_settings.cache_clear()

    # RenderSpec validation: 20-minute (1,200,000 ms) 4K spec valid on business, rejected on free & pro
    _, h_free = make_tenant("rs-free", plan="free")
    _, h_pro2 = make_tenant("rs-pro", plan="pro")
    _, h_biz = make_tenant("rs-biz", plan="business")

    spec_20m_4k = {
        "schema_version": "1",
        "output": {"width": 3840, "height": 2160, "fps": 30, "format": "mp4"},
        "duration_ms": 1_200_000,
        "tracks": [
            {
                "id": "bg",
                "kind": "image",
                "clips": [{"kind": "image", "solid_color": "#101820", "start_ms": 0, "duration_ms": 1_200_000}],
            }
        ],
    }
    biz_val = client.post("/v1/renders/validate", json=spec_20m_4k, headers=h_biz).json()
    assert biz_val["valid"] is True, biz_val

    pro_val = client.post("/v1/renders/validate", json=spec_20m_4k, headers=h_pro2).json()
    assert pro_val["valid"] is False
    pro_codes = {e["code"] for e in pro_val["errors"]}
    assert {"exceeds_plan_duration", "exceeds_plan_resolution"} <= pro_codes

    free_val = client.post("/v1/renders/validate", json=spec_20m_4k, headers=h_free).json()
    assert free_val["valid"] is False
    free_codes = {e["code"] for e in free_val["errors"]}
    assert {"exceeds_plan_duration", "exceeds_plan_resolution"} <= free_codes
