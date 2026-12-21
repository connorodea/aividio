"""Integration tests for /v1/brand-kits HTTP API, tenant isolation (404), and end-to-end branded MP4 rendering."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

import video_studio.api  # noqa: F401
from tests.caption_font_fixtures import OTF, TTF
from video_studio import fonts
from video_studio.config import get_settings
from video_studio.db import JobStatus
from video_studio.jobs import execute
from video_studio.pipeline import Providers
from video_studio.providers.base import MediaResult, Script
from video_studio.providers.offline import EspeakTTS
from video_studio.render import probe
from video_studio.timeline import Provenance


@pytest.fixture(autouse=True)
def _generous_font_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fonts, "CHECK_TIMEOUT_S", 120)


@pytest.fixture
def no_enqueue(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    return calls


def _rgba_gold_logo_bytes(size: int = 216) -> bytes:
    import io

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = 20
    draw.ellipse([pad, pad, size - pad - 1, size - pad - 1], fill=(245, 195, 24, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_clip_mp4(
    path: Path,
    *,
    duration_s: float = 1.5,
    width: int = 1080,
    height: int = 1920,
    hex_color: str = "0xB91630",
    with_audio: bool = True,
    freq_hz: float = 523.25,
) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={hex_color}:s={width}x{height}:r=30:d={duration_s}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_s}",
        ]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-f", "mp4", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    return path


def _extract_frame(mp4_path: Path, at_s: float, out_png: Path) -> Image.Image:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-ss",
            f"{at_s:.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return Image.open(out_png).convert("RGB")


def test_brand_kit_api_crud_assets_and_validation(client, make_tenant, tmp_path: Path) -> None:
    _, headers = make_tenant("bk-crud")

    # No default yet -> 404
    assert client.get("/v1/brand-kits/default", headers=headers).status_code == 404
    assert client.get("/v1/brand-kits", headers=headers).json() == []

    # Create primary default brand kit
    r = client.post(
        "/v1/brand-kits",
        json={
            "name": "Acme Tech",
            "is_default": True,
            "colors": {
                "primary_text_color": "#00f5d4",
                "stroke_color": "#050816",
                "box_color": "#0b132bd0",
                "highlight_color": "#ffe14d",
                "font_size": 74,
                "stroke_width": 6,
                "y_ratio": 0.72,
            },
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    kit = r.json()
    kit_id = kit["id"]
    assert kit["name"] == "Acme Tech"
    assert kit["slug"] == "acme-tech"
    assert kit["is_default"] is True
    assert kit["colors"]["primary_text_color"] == "#00F5D4"
    assert kit["logo"] is None and kit["font"] is None

    # Default & get endpoints
    assert client.get("/v1/brand-kits/default", headers=headers).json()["id"] == kit_id
    assert client.get(f"/v1/brand-kits/{kit_id}", headers=headers).json()["id"] == kit_id

    # Upload logo, font (TTF then OTF), intro, outro
    logo_bytes = _rgba_gold_logo_bytes()
    r_logo = client.put(
        f"/v1/brand-kits/{kit_id}/logo",
        params={
            "filename": "acme.png",
            "position": "top-right",
            "opacity": 0.85,
            "scale_width_ratio": 0.20,
            "margin_px": 48,
        },
        content=logo_bytes,
        headers=headers,
    )
    assert r_logo.status_code == 200, r_logo.text
    assert r_logo.json()["logo"]["has_alpha"] is True
    assert r_logo.json()["logo"]["position"] == "top-right"
    assert "rel_path" not in r_logo.json()["logo"]

    r_font = client.put(
        f"/v1/brand-kits/{kit_id}/font",
        params={"filename": "brand.ttf"},
        content=TTF.read_bytes(),
        headers=headers,
    )
    assert r_font.status_code == 200, r_font.text
    assert r_font.json()["font"]["format"] == "ttf"

    r_font_otf = client.put(
        f"/v1/brand-kits/{kit_id}/font",
        params={"filename": "brand.otf"},
        content=OTF.read_bytes(),
        headers=headers,
    )
    assert r_font_otf.status_code == 200, r_font_otf.text
    assert r_font_otf.json()["font"]["format"] == "otf"

    intro_mp4 = _make_clip_mp4(tmp_path / "intro.mp4", duration_s=1.0, width=360, height=640, hex_color="0xB91630")
    outro_mp4 = _make_clip_mp4(
        tmp_path / "outro.mp4", duration_s=1.0, width=360, height=640, hex_color="0x0E9B52", with_audio=False
    )

    r_intro = client.put(
        f"/v1/brand-kits/{kit_id}/intro",
        params={"filename": "intro.mp4"},
        content=intro_mp4.read_bytes(),
        headers=headers,
    )
    assert r_intro.status_code == 200, r_intro.text
    assert r_intro.json()["intro_clip"]["has_audio"] is True

    r_outro = client.put(
        f"/v1/brand-kits/{kit_id}/outro",
        params={"filename": "outro.mp4"},
        content=outro_mp4.read_bytes(),
        headers=headers,
    )
    assert r_outro.status_code == 200, r_outro.text
    assert r_outro.json()["outro_clip"]["has_audio"] is False

    # PATCH metadata, logo placement, and clear box_color
    r_patch = client.patch(
        f"/v1/brand-kits/{kit_id}",
        json={
            "name": "Acme Updated",
            "colors": {"box_color": None},
            "logo_position": "bottom-left",
            "logo_opacity": 0.65,
        },
        headers=headers,
    )
    assert r_patch.status_code == 200, r_patch.text
    patched = r_patch.json()
    assert patched["name"] == "Acme Updated"
    assert patched["colors"]["box_color"] is None
    assert patched["colors"]["primary_text_color"] == "#00F5D4"
    assert patched["logo"]["position"] == "bottom-left"
    assert patched["logo"]["opacity"] == pytest.approx(0.65)
    assert patched["intro_clip"] is not None and patched["outro_clip"] is not None

    # PATCH clear_outro removes only outro
    r_clear = client.patch(f"/v1/brand-kits/{kit_id}", json={"clear_outro": True}, headers=headers)
    assert r_clear.status_code == 200
    assert r_clear.json()["outro_clip"] is None
    assert r_clear.json()["intro_clip"] is not None

    # Negative validation checks (422)
    assert (
        client.post(
            "/v1/brand-kits",
            json={"name": "Bad Color", "colors": {"primary_text_color": "neon-blue"}},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/brand-kits",
            json={"name": "Extra Key", "unexpected": True},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/logo",
            params={"filename": "bad.png"},
            content=b"not-an-image",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/font",
            params={"filename": "bad.ttf"},
            content=b"not-a-font",
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/intro",
            params={"filename": "bad.mp4"},
            content=b"not-a-video",
            headers=headers,
        ).status_code
        == 422
    )

    # Second default kit flips the first kit's is_default -> False
    r2 = client.post("/v1/brand-kits", json={"name": "Holiday Kit", "is_default": True}, headers=headers)
    assert r2.status_code == 201
    kit2_id = r2.json()["id"]
    listed = client.get("/v1/brand-kits", headers=headers).json()
    assert [k["id"] for k in listed] == [kit2_id, kit_id]
    assert listed[0]["is_default"] is True and listed[1]["is_default"] is False

    # Cannot update logo placement on kit without a logo -> 422
    assert (
        client.patch(f"/v1/brand-kits/{kit2_id}", json={"logo_position": "top-left"}, headers=headers).status_code
        == 422
    )

    # Delete returns 200 and subsequent GET returns 404
    assert client.delete(f"/v1/brand-kits/{kit_id}", headers=headers).json() == {"deleted": kit_id}
    assert client.get(f"/v1/brand-kits/{kit_id}", headers=headers).status_code == 404
    assert client.delete(f"/v1/brand-kits/{kit_id}", headers=headers).status_code == 404


def test_brand_kit_api_strict_404_tenant_isolation(client, make_tenant, tmp_path: Path, no_enqueue) -> None:
    _, headers_a = make_tenant("bk-iso-a")
    _, headers_b = make_tenant("bk-iso-b")

    kit_a = client.post("/v1/brand-kits", json={"name": "Tenant A Kit", "is_default": True}, headers=headers_a).json()
    kit_id = kit_a["id"]
    logo_bytes = _rgba_gold_logo_bytes()
    clip_bytes = _make_clip_mp4(tmp_path / "clip.mp4", duration_s=1.0, width=360, height=640).read_bytes()

    # Tenant B cannot see, update, upload to, delete, or submit jobs with Tenant A's kit -> 404 everywhere.
    assert client.get("/v1/brand-kits", headers=headers_b).json() == []
    assert client.get("/v1/brand-kits/default", headers=headers_b).status_code == 404
    assert client.get(f"/v1/brand-kits/{kit_id}", headers=headers_b).status_code == 404
    assert client.get("/v1/brand-kits/not-a-uuid", headers=headers_b).status_code == 404
    assert client.patch(f"/v1/brand-kits/{kit_id}", json={"name": "Hijack"}, headers=headers_b).status_code == 404
    assert client.delete(f"/v1/brand-kits/{kit_id}", headers=headers_b).status_code == 404
    assert client.put(f"/v1/brand-kits/{kit_id}/logo", content=logo_bytes, headers=headers_b).status_code == 404
    assert client.put(f"/v1/brand-kits/{kit_id}/font", content=TTF.read_bytes(), headers=headers_b).status_code == 404
    assert client.put(f"/v1/brand-kits/{kit_id}/intro", content=clip_bytes, headers=headers_b).status_code == 404
    assert client.put(f"/v1/brand-kits/{kit_id}/outro", content=clip_bytes, headers=headers_b).status_code == 404
    assert (
        client.post(
            "/v1/jobs", json={"topic": "Cross tenant attempt", "brand_kit_id": kit_id}, headers=headers_b
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/jobs", json={"topic": "Cross tenant alias", "brand_kit": kit_id}, headers=headers_b
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/jobs", json={"topic": "Missing default kit", "brand_kit": "default"}, headers=headers_b
        ).status_code
        == 404
    )


def test_job_creation_with_brand_kit_idempotency_and_validation(client, make_tenant, no_enqueue) -> None:
    _, headers = make_tenant("bk-jobs")
    k1 = client.post("/v1/brand-kits", json={"name": "Kit One", "is_default": True}, headers=headers).json()
    k2 = client.post("/v1/brand-kits", json={"name": "Kit Two"}, headers=headers).json()

    # Idempotent replay with brand_kit_id
    hdr = {**headers, "Idempotency-Key": "bk-idem-1"}
    r1 = client.post("/v1/jobs", json={"topic": "How tides work", "brand_kit_id": k1["id"]}, headers=hdr)
    assert r1.status_code == 202, r1.text
    job1 = r1.json()
    assert job1["options"]["brand_kit"]["id"] == k1["id"]
    assert job1["options"]["brand_kit"]["source"] == "brand_kit_store"

    r1_dup = client.post("/v1/jobs", json={"topic": "How tides work", "brand_kit_id": k1["id"]}, headers=hdr)
    assert r1_dup.status_code == 202
    assert r1_dup.json()["id"] == job1["id"]

    # Reusing idempotency key with different brand kit -> 409
    r_conflict = client.post("/v1/jobs", json={"topic": "How tides work", "brand_kit_id": k2["id"]}, headers=hdr)
    assert r_conflict.status_code == 409

    # Using brand_kit="default" alias
    hdr_def = {**headers, "Idempotency-Key": "bk-idem-default"}
    r_def = client.post("/v1/jobs", json={"topic": "Why clouds float", "brand_kit": "default"}, headers=hdr_def)
    assert r_def.status_code == 202, r_def.text
    assert r_def.json()["options"]["brand_kit"]["id"] == k1["id"]
    assert r_def.json()["options"]["brand_kit"]["requested"] == "default"
    r_def_dup = client.post("/v1/jobs", json={"topic": "Why clouds float", "brand_kit": "default"}, headers=hdr_def)
    assert r_def_dup.status_code == 202 and r_def_dup.json()["id"] == r_def.json()["id"]

    # Conflicting brand_kit + brand_kit_id -> 422
    assert (
        client.post(
            "/v1/jobs",
            json={"topic": "Conflict body", "brand_kit_id": k1["id"], "brand_kit": k2["id"]},
            headers=headers,
        ).status_code
        == 422
    )
    # Brand kit with source_upload_id -> 422
    assert (
        client.post(
            "/v1/jobs",
            json={"source_upload_id": str(uuid.uuid4()), "brand_kit": k1["id"]},
            headers=headers,
        ).status_code
        == 422
    )


class _SolidCobaltMedia:
    """Deterministic solid deep-cobalt 1080x1920 image provider so logo + caption pixels are unambiguous."""

    name = "test-cobalt"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"scene_{index:02d}.png"
        Image.new("RGB", (width, height), (14, 34, 96)).save(path, format="PNG")
        return MediaResult(
            path=path,
            kind="image",
            provenance=Provenance(source="synthetic-test", license="public-domain"),
        )


class _ShortScript:
    name = "test-script"

    def generate(self, topic: str) -> Script:
        return Script(
            title=topic,
            sentences=["Brand kits apply your logo, colors, custom font, and bumpers."],
            search_terms=["cobalt background"],
        )


@pytest.mark.slow
def test_end_to_end_api_job_with_brand_kit_renders_verified_mp4(
    client, make_tenant, tmp_path: Path, no_enqueue
) -> None:
    """Full API -> job execution -> signed download -> ffprobe & pixel proof of logo, captions, intro/outro."""
    _, headers = make_tenant("bk-e2e-mp4")

    # 1. Create Brand Kit via API with Neon Cyan captions, Gold logo, custom font, Crimson intro & Emerald outro
    kit = client.post(
        "/v1/brand-kits",
        json={
            "name": "E2E Verified Brand",
            "is_default": True,
            "colors": {
                "primary_text_color": "#00F5D4",
                "stroke_color": "#050816",
                "box_color": "#0B132BD0",
                "highlight_color": "#FFE14D",
                "font_size": 74,
                "stroke_width": 6,
            },
        },
        headers=headers,
    ).json()
    kit_id = kit["id"]

    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/logo",
            params={
                "filename": "gold_badge.png",
                "position": "top-right",
                "opacity": 0.90,
                "scale_width_ratio": 0.20,
                "margin_px": 48,
            },
            content=_rgba_gold_logo_bytes(216),
            headers=headers,
        ).status_code
        == 200
    )

    # Use DejaVu Sans Bold (valid TTF with full Latin glyph coverage) for legible custom font proof.
    from video_studio.render import FONT_PATH

    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/font",
            params={"filename": "dejavu_brand.ttf"},
            content=Path(FONT_PATH).read_bytes(),
            headers=headers,
        ).status_code
        == 200
    )

    intro_path = _make_clip_mp4(
        tmp_path / "intro.mp4",
        duration_s=1.5,
        width=1080,
        height=1920,
        hex_color="0xB91630",
        with_audio=True,
        freq_hz=523.25,
    )
    outro_path = _make_clip_mp4(
        tmp_path / "outro.mp4",
        duration_s=1.5,
        width=1080,
        height=1920,
        hex_color="0x0E9B52",
        with_audio=True,
        freq_hz=659.25,
    )
    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/intro",
            params={"filename": "intro.mp4"},
            content=intro_path.read_bytes(),
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/v1/brand-kits/{kit_id}/outro",
            params={"filename": "outro.mp4"},
            content=outro_path.read_bytes(),
            headers=headers,
        ).status_code
        == 200
    )

    # 2. Create job via POST /v1/jobs with brand_kit_id
    r_job = client.post(
        "/v1/jobs",
        json={"topic": "Branded Video Proof", "brand_kit_id": kit_id, "effects": False},
        headers=headers,
    )
    assert r_job.status_code == 202, r_job.text
    job_id = uuid.UUID(r_job.json()["id"])

    # 3. Execute job via real worker execute() with offline TTS + deterministic solid media
    providers = Providers(script=_ShortScript(), media=_SolidCobaltMedia(), tts=EspeakTTS())
    final_status = execute(job_id, get_settings(), providers, final_attempt=True)
    assert final_status == JobStatus.SUCCEEDED

    # 4. Inspect finished job and download output.mp4 via signed URL
    finished = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert finished["status"] == "succeeded"
    assert finished["result"]["brand_kit_id"] == kit_id

    files = client.get(f"/v1/jobs/{job_id}/files", headers=headers).json()["files"]
    assert "output.mp4" in files and "captions.srt" in files
    mp4_resp = client.get(files["output.mp4"])
    assert mp4_resp.status_code == 200
    out_mp4 = tmp_path / "api_branded_output.mp4"
    out_mp4.write_bytes(mp4_resp.content)

    # 5. ffprobe verification: 1080x1920, H.264 + AAC, audible audio, duration > intro + outro (3000ms)
    info = probe(out_mp4)
    streams = info["streams"]
    v_stream = next(s for s in streams if s["codec_type"] == "video")
    a_stream = next(s for s in streams if s["codec_type"] == "audio")
    assert (int(v_stream["width"]), int(v_stream["height"])) == (1080, 1920)
    assert v_stream["codec_name"] == "h264"
    assert a_stream["codec_name"] == "aac"
    total_dur_s = float(info["format"]["duration"])
    assert total_dur_s >= 4.0, f"expected intro (1.5s) + body + outro (1.5s), got {total_dur_s}s"
    assert abs(total_dur_s * 1000 - finished["result"]["duration_ms"]) <= 150

    # 6. Pixel proof of Crimson intro, Cobalt body + Gold top-right watermark + Neon Cyan captions, and Emerald outro
    frame_intro = _extract_frame(out_mp4, 0.5, tmp_path / "frame_intro.png")
    r_i, g_i, b_i = frame_intro.getpixel((540, 960))
    assert r_i > 140 and r_i > g_i + 70 and r_i > b_i + 70, f"expected crimson intro center, got {(r_i, g_i, b_i)}"

    frame_body = _extract_frame(out_mp4, 2.2, tmp_path / "frame_body.png")
    # Body background is cobalt blue (center-left away from logo/captions)
    r_b, g_b, b_b = frame_body.getpixel((200, 500))
    assert b_b > 70 and b_b > r_b + 30, f"expected cobalt body background, got {(r_b, g_b, b_b)}"
    # Top-right logo watermark center: x = 1080 - 216 - 48 + 108 = 924, y = 48 + 108 = 156
    r_l, g_l, b_l = frame_body.getpixel((924, 156))
    assert r_l > 170 and g_l > 130 and b_l < 90, f"expected gold top-right watermark, got {(r_l, g_l, b_l)}"
    # Neon cyan captions rendered near y_ratio=0.72 (~y=1380)
    cyan_pixels = 0
    for y in range(1200, 1560, 4):
        for x in range(120, 960, 4):
            pr, pg, pb = frame_body.getpixel((x, y))
            if pg > 180 and pb > 160 and pr < 110:
                cyan_pixels += 1
    assert cyan_pixels >= 25, f"expected neon cyan brand caption pixels in body frame, found {cyan_pixels}"

    frame_outro = _extract_frame(out_mp4, max(total_dur_s - 0.5, 3.0), tmp_path / "frame_outro.png")
    r_o, g_o, b_o = frame_outro.getpixel((540, 960))
    assert g_o > 120 and g_o > r_o + 50 and g_o > b_o + 30, f"expected emerald outro center, got {(r_o, g_o, b_o)}"

    # Verify captions.srt timestamps are shifted past the 1500ms intro
    srt_resp = client.get(files["captions.srt"])
    assert srt_resp.status_code == 200
    assert "00:00:01," in srt_resp.text or "00:00:02," in srt_resp.text, srt_resp.text
    assert json.loads(json.dumps(finished["result"]))["brand_kit_id"] == kit_id
