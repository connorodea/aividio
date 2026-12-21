"""Offline tests for segmentation & background-removal tools (`video_studio.tools.segment`).

All hosted provider HTTP calls (fal.ai, Replicate) are stubbed via ``httpx.MockTransport`` and
local ML backends (``rembg``, ``sam2``) are exercised via lightweight stubs — no network access
or model weight downloads occur during tests. Tiny real images (PIL) and videos (ffmpeg lavfi
``testsrc`` + ``sine``) verify full end-to-end processing and encoding.
"""

from __future__ import annotations

import io
import json
import socket
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import numpy as np
import pytest
from PIL import Image, ImageDraw

from video_studio.config import Settings
from video_studio.providers import netguard
from video_studio.providers.fal import FalClient
from video_studio.providers.replicate import ReplicateClient
from video_studio.tools import TOOLS, get_tool
from video_studio.tools import segment as seg
from video_studio.tools.base import Tool, ToolInputError

FAL_BIREFNET_SUBMIT = "https://queue.fal.run/fal-ai/birefnet/v2"
FAL_SAM2_SUBMIT = "https://queue.fal.run/fal-ai/sam2/video"
FAL_STATUS = "https://queue.fal.run/requests/r1/status"
FAL_RESULT = "https://queue.fal.run/requests/r1"
FAL_OUT_IMG = "https://media.fal.run/cutout.png"
FAL_OUT_VID = "https://media.fal.run/mask.mp4"

REP_API = "https://api.replicate.com/v1"
REP_BIREFNET_CREATE = f"{REP_API}/models/men1scus/birefnet/predictions"
REP_SAM2_CREATE = f"{REP_API}/models/meta/sam-2-video/predictions"
REP_OUT_IMG = "https://replicate.delivery/seg/cutout.png"
REP_OUT_VID = "https://replicate.delivery/seg/mask.mp4"


# ---------------------------------------------------------------------------
# Tiny fixture builders
# ---------------------------------------------------------------------------


def _make_subject_image(path: Path, size: tuple[int, int] = (64, 64)) -> Path:
    """Blue background with a red subject square in the center."""
    img = Image.new("RGB", size, (20, 60, 200))
    w, h = size
    draw = ImageDraw.Draw(img)
    draw.rectangle([w // 4, h // 4, 3 * w // 4 - 1, 3 * h // 4 - 1], fill=(220, 30, 30))
    img.save(path, format="PNG")
    return path


def _make_cutout_png_bytes(size: tuple[int, int] = (64, 64), *, alpha_val: int = 255) -> bytes:
    """RGBA cutout keeping only the center square opaque."""
    w, h = size
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([w // 4, h // 4, 3 * w // 4 - 1, 3 * h // 4 - 1], fill=(220, 30, 30, alpha_val))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_graphic_image(path: Path, size: tuple[int, int] = (48, 24)) -> Path:
    img = Image.new("RGBA", size, (250, 210, 20, 230))
    img.save(path, format="PNG")
    return path


def _make_test_video(path: Path, *, width: int = 64, height: int = 64, fps: int = 10, duration_s: float = 0.4) -> Path:
    """Generate a tiny real MP4 with lavfi testsrc video and sine audio."""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size={width}x{height}:rate={fps}:duration={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _make_mask_video_bytes(
    tmp_path: Path, *, width: int = 64, height: int = 64, fps: int = 10, n_frames: int = 4
) -> bytes:
    """Create a tiny binary mask MP4 where a white square translates smoothly across frames."""
    frames_dir = tmp_path / "stub_mask_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n_frames):
        im = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(im)
        x0 = 12 + i * 3
        draw.rectangle([x0, 16, x0 + 20, 36], fill=(255, 255, 255))
        im.save(frames_dir / f"frame_{i + 1:06d}.png", format="PNG")
    out = tmp_path / "stub_mask.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-framerate",
        str(fps),
        "-i",
        str(frames_dir / "frame_%06d.png"),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return out.read_bytes()


def _ffprobe(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.wall = 1_000_000.0

    def clock(self) -> float:
        return self.now

    def wall_clock(self) -> float:
        return self.wall

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.wall += seconds


@pytest.fixture(autouse=True)
def _public_dns_for_provider_downloads(monkeypatch):
    """Avoid real DNS queries inside netguard.require_public_https during stubbed HTTP tests."""
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda host, port, proto=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )


def _patch_settings(monkeypatch, **kwargs) -> Settings:
    defaults: dict[str, Any] = {
        "fal_api_key": "",
        "replicate_api_token": "",
        "media_provider": "procedural",
    }
    defaults.update(kwargs)
    s = Settings(**defaults)
    monkeypatch.setattr(seg, "_current_settings", lambda: s)
    return s


def _patch_fal(monkeypatch, routes: dict[str, Any], log: list[httpx.Request]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        url = str(request.url)
        if url not in routes:
            raise AssertionError(f"unexpected fal request: {request.method} {url}")
        resp = routes[url](request)
        return resp if isinstance(resp, httpx.Response) else httpx.Response(200, json=resp)

    def factory(api_key: str) -> FalClient:
        clock = _FakeClock()
        http = httpx.Client(transport=httpx.MockTransport(handler))
        return FalClient(
            api_key,
            client=http,
            poll_interval_s=0.01,
            timeout_s=10.0,
            sleep=clock.sleep,
            clock=clock.clock,
        )

    monkeypatch.setattr(seg, "_fal_client", factory)


def _patch_replicate(monkeypatch, routes: dict[str, Any], log: list[httpx.Request]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        key = f"{request.method} {request.url}"
        if key not in routes:
            raise AssertionError(f"unexpected replicate request: {key}")
        resp = routes[key](request)
        return resp if isinstance(resp, httpx.Response) else httpx.Response(200, json=resp)

    def factory(api_token: str, timeout_s: float = 300.0) -> ReplicateClient:
        clock = _FakeClock()
        http = httpx.Client(transport=httpx.MockTransport(handler))
        return ReplicateClient(
            api_token,
            client=http,
            poll_interval_s=0.01,
            timeout_s=10.0,
            sleep=clock.sleep,
            clock=clock.clock,
            wall_clock=clock.wall_clock,
        )

    monkeypatch.setattr(seg, "_replicate_client", factory)


def _fal_image_routes(png_bytes: bytes) -> dict[str, Any]:
    return {
        FAL_BIREFNET_SUBMIT: lambda r: {"request_id": "r1", "status_url": FAL_STATUS, "response_url": FAL_RESULT},
        FAL_STATUS: lambda r: {"status": "COMPLETED"},
        FAL_RESULT: lambda r: {"image": {"url": FAL_OUT_IMG, "content_type": "image/png"}},
        FAL_OUT_IMG: lambda r: httpx.Response(200, content=png_bytes),
    }


def _rep_image_routes(png_bytes: bytes) -> dict[str, Any]:
    return {
        f"POST {REP_BIREFNET_CREATE}": lambda r: httpx.Response(
            201,
            json={"id": "p1", "status": "succeeded", "output": REP_OUT_IMG, "urls": {}},
        ),
        f"GET {REP_OUT_IMG}": lambda r: httpx.Response(200, content=png_bytes),
    }


# ---------------------------------------------------------------------------
# Registry, schemas, availability & license guards
# ---------------------------------------------------------------------------


EXPECTED_TOOLS = (
    "bg-remove-image",
    "bg-remove-product",
    "bg-remove-video",
    "video-mask",
    "text-behind-subject",
)


def test_registry_loads_all_segment_tools_and_schemas_are_valid():
    for name in EXPECTED_TOOLS:
        assert name in TOOLS
        tool = get_tool(name)
        assert isinstance(tool, Tool)
        assert tool.name == name
        assert tool.category in ("image", "video", "audio")
        assert tool.summary.strip()
        assert isinstance(tool.inputs, dict) and tool.inputs
        assert "MIT" in tool.license or "Apache-2.0" in tool.license
        jsonschema.Draft202012Validator.check_schema(tool.params_schema)

    with pytest.raises(KeyError):
        get_tool("does-not-exist-tool")


def test_available_reports_missing_keys_and_detects_configured_backends(monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="", replicate_api_token="")
    monkeypatch.setattr(seg, "_has_module", lambda name: False)

    for name in EXPECTED_TOOLS:
        ok, reason = get_tool(name).available()
        assert ok is False
        assert "VS_FAL_API_KEY" in reason or "VS_REPLICATE_API_TOKEN" in reason

    _patch_settings(monkeypatch, fal_api_key="fal_test_key")
    for name in EXPECTED_TOOLS:
        ok, reason = get_tool(name).available()
        assert ok is True and reason == ""


def test_noncommercial_models_are_refused(tmp_path):
    img = _make_subject_image(tmp_path / "in.png")
    tool = get_tool("bg-remove-image")
    for forbidden in ("bria-rmbg-2.0", "RMBG-2.0", "bria"):
        with pytest.raises(ToolInputError) as exc_info:
            tool.validate({"image": img}, {"model": forbidden})
        assert any("non-commercial" in e["message"] or "must be one of" in e["message"] for e in exc_info.value.errors)


# ---------------------------------------------------------------------------
# Tool 1: bg-remove-image
# ---------------------------------------------------------------------------


def test_bg_remove_image_fal_transparent_and_mask(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_test_key", media_provider="fal")
    log: list[httpx.Request] = []
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes()), log)

    img = _make_subject_image(tmp_path / "subject.png")
    out_dir = tmp_path / "out"
    res = get_tool("bg-remove-image").run(
        {"image": img},
        {"backend": "auto", "model": "birefnet-general-lite", "return_mask": True},
        out_dir,
    )

    assert len(res.files) == 2
    cutout_path, mask_path = res.files
    assert cutout_path.name == "cutout.png" and cutout_path.is_file()
    assert mask_path.name == "mask.png" and mask_path.is_file()
    assert res.data["backend"] == "fal"
    assert res.data["license"] == "MIT"
    assert res.data["bbox"] == [16, 16, 48, 48]
    assert 0.2 <= res.data["foreground_ratio"] <= 0.3

    with Image.open(cutout_path) as out_im:
        assert out_im.mode == "RGBA"
        assert out_im.getpixel((0, 0))[3] == 0
        assert out_im.getpixel((32, 32))[3] == 255

    submit_body = json.loads(log[0].content)
    assert submit_body["image_url"].startswith("data:image/png;base64,")
    assert submit_body["model"] == "General Use (Light)"
    assert log[0].headers["Authorization"] == "Key fal_test_key"


def test_bg_remove_image_replicate_solid_background_and_jpg(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, replicate_api_token="r8_test_token")
    log: list[httpx.Request] = []
    _patch_replicate(monkeypatch, _rep_image_routes(_make_cutout_png_bytes()), log)

    img = _make_subject_image(tmp_path / "subject.png")
    res = get_tool("bg-remove-image").run(
        {"image": img},
        {
            "backend": "replicate",
            "output_format": "jpg",
            "background_color": "#00ff00",
            "alpha_threshold": 128,
            "feather_px": 0.5,
        },
        tmp_path / "out",
    )

    assert len(res.files) == 1
    out_path = res.files[0]
    assert out_path.suffix == ".jpg"
    assert res.data["backend"] == "replicate"
    with Image.open(out_path) as out_im:
        assert out_im.mode == "RGB"
        r, g, b = out_im.getpixel((2, 2))
        assert g > 200 and r < 40 and b < 40
        sr, sg, sb = out_im.getpixel((32, 32))
        assert sr > 180 and sg < 60


def test_bg_remove_image_local_rembg_backend(tmp_path, monkeypatch):
    _patch_settings(monkeypatch)
    monkeypatch.setattr(seg, "_has_module", lambda name: name == "rembg")

    fake_rembg = types.ModuleType("rembg")
    seen_models: list[str] = []

    def fake_new_session(model_name: str):
        seen_models.append(model_name)
        return {"model": model_name}

    def fake_remove(image: Image.Image, session=None):
        return Image.open(io.BytesIO(_make_cutout_png_bytes(image.size)))

    fake_rembg.new_session = fake_new_session  # type: ignore[attr-defined]
    fake_rembg.remove = fake_remove  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rembg", fake_rembg)

    img = _make_subject_image(tmp_path / "subject.png")
    res = get_tool("bg-remove-image").run(
        {"image": img},
        {"backend": "local", "model": "u2net"},
        tmp_path / "out",
    )
    assert seen_models == ["u2net"]
    assert res.data["backend"] == "local"
    assert res.data["license"] == "Apache-2.0"
    assert res.files[0].is_file()


def test_bg_remove_image_validation_errors(tmp_path):
    tool = get_tool("bg-remove-image")
    img = _make_subject_image(tmp_path / "ok.png")

    with pytest.raises(ToolInputError):
        tool.validate({}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"image": img}, {"unknown_key": 1})
    with pytest.raises(ToolInputError):
        tool.validate({"image": img}, {"output_format": "jpg", "background_color": "transparent"})


# ---------------------------------------------------------------------------
# Tool 2: bg-remove-product
# ---------------------------------------------------------------------------


def test_bg_remove_product_tight_crop_white_and_drop_shadow(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes((120, 120))), [])

    img = _make_subject_image(tmp_path / "prod.png", size=(120, 120))
    res = get_tool("bg-remove-product").run(
        {"image": img},
        {
            "tight_crop": True,
            "padding_px": 10,
            "background": "white",
            "shadow": "drop",
            "shadow_opacity": 0.5,
            "shadow_blur_px": 4.0,
            "shadow_offset_y": 8,
        },
        tmp_path / "out",
    )

    out_path = res.files[0]
    assert out_path.name == "product.png" and out_path.is_file()
    assert res.data["crop_bbox"] == [30, 30, 90, 90]
    # Tight cropped 60x60 subject + padding (smaller than original 120x120).
    assert res.data["width"] == 80
    assert res.data["height"] < 120

    with Image.open(out_path) as out_im:
        # Top-left corner is pure white background.
        assert out_im.getpixel((1, 1))[:3] == (255, 255, 255)
        # Drop shadow darkens white background just below the subject.
        arr = np.asarray(out_im.convert("RGB"))
        bottom_band = arr[-10:, 20:60]
        assert bottom_band.min() < 245


def test_bg_remove_product_contact_shadow_transparent_square(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, replicate_api_token="r8_tok")
    _patch_replicate(monkeypatch, _rep_image_routes(_make_cutout_png_bytes((100, 80))), [])

    img = _make_subject_image(tmp_path / "prod2.png", size=(100, 80))
    res = get_tool("bg-remove-product").run(
        {"image": img},
        {
            "background": "transparent",
            "square": True,
            "canvas_size": 96,
            "padding_px": 8,
            "shadow": "contact",
            "shadow_opacity": 0.6,
            "shadow_blur_px": 3.0,
        },
        tmp_path / "out",
    )

    out_path = res.files[0]
    with Image.open(out_path) as out_im:
        assert out_im.size == (96, 96)
        assert out_im.mode == "RGBA"
        # Top-left corner stays transparent.
        assert out_im.getpixel((1, 1))[3] == 0
        # Center of product is opaque red.
        assert out_im.getpixel((48, 44))[3] == 255


# ---------------------------------------------------------------------------
# Tool 3: bg-remove-video (per-frame matting + temporal smoothing)
# ---------------------------------------------------------------------------


def test_temporal_smoothing_reduces_flicker_while_preserving_motion():
    # Static RGB scene with noisy flickering alpha across 5 frames.
    static_rgb = [np.full((16, 16, 3), 0.5, dtype=np.float32) for _ in range(5)]
    noisy_alphas = [np.full((16, 16), v, dtype=np.float32) for v in (0.9, 0.2, 0.9, 0.2, 0.9)]
    smoothed = seg._smooth_alpha_sequence(static_rgb, noisy_alphas, strength=0.7)
    raw_var = float(np.var([a[8, 8] for a in noisy_alphas]))
    smooth_var = float(np.var([a[8, 8] for a in smoothed]))
    assert smooth_var < raw_var * 0.4

    # Sharp scene change at frame 2: motion-adaptive weight should avoid smearing across cut.
    cut_rgb = [
        np.zeros((16, 16, 3), dtype=np.float32),
        np.ones((16, 16, 3), dtype=np.float32),
    ]
    cut_alphas = [
        np.zeros((16, 16), dtype=np.float32),
        np.ones((16, 16), dtype=np.float32),
    ]
    cut_smooth = seg._smooth_alpha_sequence(cut_rgb, cut_alphas, strength=0.8)
    assert float(cut_smooth[1][8, 8]) > 0.98


@pytest.mark.parametrize(
    ("output_mode", "expected_ext", "expected_codec"),
    [
        ("webm_alpha", ".webm", "vp9"),
        ("prores4444", ".mov", "prores"),
        ("composite_color", ".mp4", "h264"),
    ],
)
def test_bg_remove_video_output_modes(tmp_path, monkeypatch, output_mode, expected_ext, expected_codec):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes((64, 64))), [])

    vid = _make_test_video(tmp_path / "clip.mp4", width=64, height=64, fps=10, duration_s=0.3)
    res = get_tool("bg-remove-video").run(
        {"video": vid},
        {
            "output_mode": output_mode,
            "background_color": "#00ff00",
            "temporal_smoothing": 0.4,
            "keep_audio": True,
        },
        tmp_path / f"out_{output_mode}",
    )

    out_path = res.files[0]
    assert out_path.suffix == expected_ext and out_path.is_file() and out_path.stat().st_size > 0
    assert res.data["frames"] >= 2
    assert res.data["has_audio"] is True

    info = _ffprobe(out_path)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    assert v_stream["codec_name"] == expected_codec
    assert a_stream is not None
    if output_mode == "prores4444":
        assert "yuva444" in v_stream["pix_fmt"]


def test_bg_remove_video_composite_image(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, replicate_api_token="r8_tok")
    _patch_replicate(monkeypatch, _rep_image_routes(_make_cutout_png_bytes((64, 64))), [])

    vid = _make_test_video(tmp_path / "clip.mp4", width=64, height=64, fps=10, duration_s=0.3)
    bg_img = tmp_path / "bg.png"
    Image.new("RGB", (128, 128), (10, 180, 90)).save(bg_img, format="PNG")

    tool = get_tool("bg-remove-video")
    # Missing background_image raises ToolInputError.
    with pytest.raises(ToolInputError):
        tool.validate({"video": vid}, {"output_mode": "composite_image"})

    res = tool.run(
        {"video": vid, "background_image": bg_img},
        {"output_mode": "composite_image", "temporal_smoothing": 0.3},
        tmp_path / "out_bg",
    )
    out_path = res.files[0]
    assert out_path.suffix == ".mp4" and out_path.is_file()
    info = _ffprobe(out_path)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v_stream["width"] == 64 and v_stream["height"] == 64


# ---------------------------------------------------------------------------
# Tool 4: video-mask (SAM 2)
# ---------------------------------------------------------------------------


def test_video_mask_fal_points_and_boxes_outputs_video_and_json(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    mask_bytes = _make_mask_video_bytes(tmp_path, width=64, height=64, fps=10, n_frames=4)
    log: list[httpx.Request] = []
    routes = {
        FAL_SAM2_SUBMIT: lambda r: {"request_id": "r1", "status_url": FAL_STATUS, "response_url": FAL_RESULT},
        FAL_STATUS: lambda r: {"status": "COMPLETED"},
        FAL_RESULT: lambda r: {"video": {"url": FAL_OUT_VID}},
        FAL_OUT_VID: lambda r: httpx.Response(200, content=mask_bytes),
    }
    _patch_fal(monkeypatch, routes, log)

    vid = _make_test_video(tmp_path / "src.mp4", width=64, height=64, fps=10, duration_s=0.4)
    res = get_tool("video-mask").run(
        {"video": vid},
        {
            "backend": "fal",
            "normalized_coords": True,
            "points": [{"x": 0.5, "y": 0.5, "label": 1, "frame_index": 0}],
            "boxes": [{"x_min": 0.2, "y_min": 0.25, "x_max": 0.6, "y_max": 0.65, "frame_index": 0}],
        },
        tmp_path / "out_mask",
    )

    assert len(res.files) == 2
    mask_vid, mask_json = res.files
    assert mask_vid.name == "mask.mp4" and mask_vid.is_file()
    assert mask_json.name == "masks.json" and mask_json.is_file()

    meta = json.loads(mask_json.read_text())
    assert meta["license"] == "Apache-2.0"
    assert meta["backend"] == "fal"
    assert meta["video"]["frame_count"] == 4
    assert len(meta["frames"]) == 4
    # Moving square shifts right across frames -> centroid X increases.
    cx0 = meta["frames"][0]["centroid"][0]
    cx3 = meta["frames"][3]["centroid"][0]
    assert cx3 > cx0
    assert meta["frames"][0]["area_px"] > 0

    submit_payload = json.loads(log[0].content)
    assert submit_payload["prompts"] == [{"x": 32, "y": 32, "label": 1, "frame_index": 0}]
    assert submit_payload["box_prompts"][0]["x_min"] == 13
    assert submit_payload["box_prompts"][0]["x_max"] == 38


def test_video_mask_replicate_box_prompt_and_invert(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, replicate_api_token="r8_tok")
    mask_bytes = _make_mask_video_bytes(tmp_path, width=64, height=64, fps=10, n_frames=3)
    log: list[httpx.Request] = []
    routes = {
        f"POST {REP_SAM2_CREATE}": lambda r: httpx.Response(
            201, json={"id": "s1", "status": "succeeded", "output": REP_OUT_VID, "urls": {}}
        ),
        f"GET {REP_OUT_VID}": lambda r: httpx.Response(200, content=mask_bytes),
    }
    _patch_replicate(monkeypatch, routes, log)

    vid = _make_test_video(tmp_path / "src2.mp4", width=64, height=64, fps=10, duration_s=0.3)
    res = get_tool("video-mask").run(
        {"video": vid},
        {
            "backend": "replicate",
            "boxes": [{"x_min": 10, "y_min": 12, "x_max": 34, "y_max": 40, "frame_index": 0}],
            "invert": True,
        },
        tmp_path / "out_rep",
    )

    assert res.data["backend"] == "replicate"
    assert res.data["inverted"] is True
    # Inverted binary mask covers most of the 64x64 frame (> 80%).
    assert res.data["frames"][0]["coverage_ratio"] > 0.8
    body = json.loads(log[0].content)["input"]
    assert body["click_coordinates"] == "[22,26]"
    assert body["mask_type"] == "binary"


def test_video_mask_local_sam2_and_validation(tmp_path, monkeypatch):
    vid = _make_test_video(tmp_path / "src3.mp4", width=64, height=64, fps=10, duration_s=0.2)
    tool = get_tool("video-mask")

    # Validation errors: no prompts, inverted box, out-of-range normalized coord.
    with pytest.raises(ToolInputError):
        tool.validate({"video": vid}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"video": vid}, {"boxes": [{"x_min": 40, "y_min": 10, "x_max": 20, "y_max": 30}]})
    with pytest.raises(ToolInputError):
        tool.validate({"video": vid}, {"normalized_coords": True, "points": [{"x": 1.5, "y": 0.5}]})

    # Stub local sam2 package.
    _patch_settings(monkeypatch)
    monkeypatch.setattr(seg, "_has_module", lambda name: name == "sam2")

    class _FakePredictor:
        def init_state(self, video_path: str):
            return {"frames": sorted(Path(video_path).glob("frame_*.png"))}

        def add_new_points_or_box(self, **kwargs):
            return None

        def propagate_in_video(self, state):
            for idx, _fp in enumerate(state["frames"]):
                mask = np.full((64, 64), -1.0, dtype=np.float32)
                mask[20:44, 20:44] = 1.0
                yield idx, [1], [mask]

    sam2_pkg = types.ModuleType("sam2")
    sam2_build = types.ModuleType("sam2.build_sam")
    sam2_build.build_sam2_video_predictor = lambda cfg, ckpt: _FakePredictor()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sam2", sam2_pkg)
    monkeypatch.setitem(sys.modules, "sam2.build_sam", sam2_build)

    res = tool.run(
        {"video": vid},
        {"backend": "local", "points": [{"x": 32, "y": 32}]},
        tmp_path / "out_local_sam2",
    )
    assert res.data["backend"] == "local"
    assert res.data["frames"][0]["bbox"] == [20, 20, 44, 44]
    assert res.files[0].is_file() and res.files[1].is_file()


# ---------------------------------------------------------------------------
# Tool 5: text-behind-subject (image & video)
# ---------------------------------------------------------------------------


def test_text_behind_subject_image_sandwiches_layer_between_bg_and_fg(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes((120, 80))), [])

    img = _make_subject_image(tmp_path / "portrait.png", size=(120, 80))
    graphic = _make_graphic_image(tmp_path / "badge.png", size=(110, 40))

    res = get_tool("text-behind-subject").run(
        {"image": img, "graphic": graphic},
        {
            "text": "HELLO",
            "color": "#ffffff",
            "font_size": 28,
            "position": "center",
            "graphic_scale": 0.95,
            "shadow": True,
        },
        tmp_path / "out_tbs_img",
    )

    out_path = res.files[0]
    assert out_path.name == "text_behind.png" and out_path.is_file()
    assert res.data["media_kind"] == "image"
    assert res.data["has_graphic"] is True

    with Image.open(out_path) as out_im:
        rgb = out_im.convert("RGB")
        # Foreground subject center (60, 40) MUST still be the red subject (foreground on top of text/graphic).
        sr, sg, sb = rgb.getpixel((60, 40))
        assert sr > 200 and sg < 50 and sb < 50
        # Background region covered by the wide yellow graphic badge (15, 40) MUST show yellow/text (not plain blue).
        gr, gg, gb = rgb.getpixel((15, 40))
        assert gr > 180 and gg > 150
        # Top-left corner outside graphic remains original blue background.
        br, bg, bb = rgb.getpixel((2, 2))
        assert bb > 180 and br < 40


def test_text_behind_subject_video_preserves_audio(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, replicate_api_token="r8_tok")
    _patch_replicate(monkeypatch, _rep_image_routes(_make_cutout_png_bytes((64, 64))), [])

    vid = _make_test_video(tmp_path / "clip.mp4", width=64, height=64, fps=10, duration_s=0.3)
    res = get_tool("text-behind-subject").run(
        {"media": vid},
        {"text": "BOOM", "font_size": 24, "position": "top", "temporal_smoothing": 0.3},
        tmp_path / "out_tbs_vid",
    )

    out_path = res.files[0]
    assert out_path.name == "text_behind.mp4" and out_path.is_file()
    assert res.data["media_kind"] == "video"
    assert res.data["frames"] >= 2
    assert res.data["has_audio"] is True

    info = _ffprobe(out_path)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    assert v_stream["codec_name"] == "h264"
    assert v_stream["width"] == 64 and v_stream["height"] == 64
    assert a_stream is not None


def test_text_behind_subject_validation_errors(tmp_path):
    tool = get_tool("text-behind-subject")
    img = _make_subject_image(tmp_path / "in.png")
    vid = _make_test_video(tmp_path / "in.mp4", width=64, height=64, fps=10, duration_s=0.2)

    with pytest.raises(ToolInputError):
        tool.validate({}, {"text": "HI"})
    with pytest.raises(ToolInputError):
        tool.validate({"image": img}, {})  # neither text nor graphic
    with pytest.raises(ToolInputError):
        tool.validate({"image": img}, {"text": "HI", "output_format": "mp4"})
    with pytest.raises(ToolInputError):
        tool.validate({"video": vid}, {"text": "HI", "output_format": "png"})


def test_bg_remove_product_custom_color_and_padding_ratio(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes((80, 80))), [])

    img = _make_subject_image(tmp_path / "prod3.png", size=(80, 80))
    res = get_tool("bg-remove-product").run(
        {"image": img},
        {
            "background": "color",
            "background_color": "#112233",
            "padding_ratio": 0.25,
            "shadow": "none",
            "output_format": "webp",
        },
        tmp_path / "out_color",
    )
    out_path = res.files[0]
    assert out_path.suffix == ".webp" and out_path.is_file()
    with Image.open(out_path) as out_im:
        # 40x40 subject + 25% (10px) padding on each side = 60x60.
        assert out_im.size == (60, 60)
        r, g, b = out_im.convert("RGB").getpixel((1, 1))
        assert abs(r - 0x11) < 15 and abs(g - 0x22) < 15 and abs(b - 0x33) < 15


def test_text_behind_subject_graphic_only_and_custom_text_options(tmp_path, monkeypatch):
    _patch_settings(monkeypatch, fal_api_key="fal_key")
    _patch_fal(monkeypatch, _fal_image_routes(_make_cutout_png_bytes((100, 80))), [])

    img = _make_subject_image(tmp_path / "p.png", size=(100, 80))
    graphic = _make_graphic_image(tmp_path / "g.png", size=(90, 30))

    # Graphic-only mode (text=None).
    res_g = get_tool("text-behind-subject").run(
        {"image": img, "graphic": graphic},
        {"position": "bottom", "opacity": 0.8},
        tmp_path / "out_graphic_only",
    )
    assert res_g.files[0].is_file() and res_g.data["text"] is None and res_g.data["has_graphic"] is True

    # Custom position + stroke + letter_spacing + feathering.
    res_t = get_tool("text-behind-subject").run(
        {"image": img},
        {
            "text": "GO\nBIG",
            "position": "custom",
            "x": 0.5,
            "y": 0.3,
            "font_size": 20,
            "letter_spacing": 2,
            "stroke_color": "#000000",
            "stroke_width": 2,
            "feather_px": 0.5,
            "output_format": "jpg",
        },
        tmp_path / "out_custom_text",
    )
    assert res_t.files[0].suffix == ".jpg" and res_t.files[0].is_file()
