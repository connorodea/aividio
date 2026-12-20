"""Tests for enhancement media tools (video-upscale, frame-interpolate, depth-map, pose-map, noise-remove).

Uses tiny generated media fixtures (ffmpeg lavfi testsrc/sine and Pillow images) and stubs hosted
Replicate/fal.ai HTTP via httpx.MockTransport so tests run offline without downloading model weights.
"""

from __future__ import annotations

import io
import json
import shutil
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
from PIL import Image

from video_studio.config import get_settings
from video_studio.providers import netguard
from video_studio.tools import TOOLS, get_tool
from video_studio.tools import enhance as enh
from video_studio.tools.base import Tool, ToolInputError, ToolOutput

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)

EXPECTED_TOOLS = ("video-upscale", "frame-interpolate", "depth-map", "pose-map", "noise-remove")


def _ff(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-y", *args],
        check=True,
        capture_output=True,
        timeout=120,
    )


def _probe(path: Path) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    return json.loads(out)["streams"]


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    """Override provider env vars with blanks (taking precedence over .env) before/after each test."""
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "")
    monkeypatch.setenv("VS_FAL_API_KEY", "")
    monkeypatch.setenv("VS_MEDIA_PROVIDER", "procedural")
    monkeypatch.setenv("VS_RNNOISE_MODEL", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub netguard DNS resolution to a public IP so MockTransport downloads pass SSRF checks."""
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda host, port, proto=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("enhance-fixtures")

    # 1. Tiny 64x48 @ 10 fps, 0.5 s H.264 video with 440 Hz sine audio.
    video_small = base / "clip.mp4"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=64x48:rate=10:duration=0.5",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=0.5:sample_rate=48000",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(video_small),
    )

    # 2. Tiny 128x96 @ 10 fps upscaled video fixture (for stubbed hosted upscale downloads).
    video_2x = base / "clip_2x.mp4"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=128x96:rate=10:duration=0.5",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-an",
        str(video_2x),
    )

    # 3. Tiny 64x48 @ 20 fps interpolated video fixture (for stubbed hosted RIFE downloads).
    video_20fps = base / "clip_20fps.mp4"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=64x48:rate=20:duration=0.5",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-an",
        str(video_20fps),
    )

    # 4. Tiny RGB image fixture via PIL.
    img_path = base / "frame.png"
    img = Image.new("RGB", (64, 48), (30, 80, 140))
    img.save(img_path, format="PNG")

    # 5. Tiny grayscale gradient depth PNG fixture (0 on left -> 255 on right).
    depth_path = base / "depth_raw.png"
    grad = np.tile(np.linspace(0, 255, 64, dtype=np.uint8), (48, 1))
    Image.fromarray(grad, mode="L").save(depth_path, format="PNG")

    # 6. Tiny noisy 1.0 s WAV (440 Hz tone + white noise).
    noisy_wav = base / "noisy.wav"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1.0:sample_rate=48000",
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=duration=1.0:color=white:amplitude=0.1:sample_rate=48000:seed=7",
        "-filter_complex",
        "[0:a][1:a]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo[o]",
        "-map",
        "[o]",
        "-c:a",
        "pcm_s16le",
        str(noisy_wav),
    )

    # 7. Tiny clean 1.0 s WAV (for stubbed hosted DeepFilterNet downloads).
    clean_wav = base / "clean.wav"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1.0:sample_rate=48000",
        "-c:a",
        "pcm_s16le",
        str(clean_wav),
    )

    # 8. Tiny noisy MP4 video (video + noisy audio).
    noisy_video = base / "noisy_video.mp4"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=64x48:rate=10:duration=1.0",
        "-i",
        str(noisy_wav),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(noisy_video),
    )

    return {
        "video_small": video_small,
        "video_2x": video_2x,
        "video_20fps": video_20fps,
        "image": img_path,
        "depth_raw": depth_path,
        "noisy_wav": noisy_wav,
        "clean_wav": clean_wav,
        "noisy_video": noisy_video,
    }


def _replicate_mock(
    output: Any,
    download_bytes: bytes | None = None,
    download_url: str = "https://replicate.delivery/test/out.bin",
    recorded: list[dict[str, Any]] | None = None,
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "/predictions" in str(request.url):
            if recorded is not None:
                recorded.append({"url": str(request.url), "body": json.loads(request.content)})
            return httpx.Response(
                200,
                json={
                    "id": "pred_1",
                    "status": "succeeded",
                    "output": output,
                    "urls": {
                        "get": "https://api.replicate.com/v1/predictions/pred_1",
                        "cancel": "https://api.replicate.com/v1/predictions/pred_1/cancel",
                    },
                },
            )
        if request.method == "GET" and str(request.url) == download_url and download_bytes is not None:
            return httpx.Response(200, content=download_bytes)
        raise AssertionError(f"unexpected HTTP request: {request.method} {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


def _fal_mock(
    result_payload: dict[str, Any],
    download_bytes: bytes | None = None,
    download_url: str = "https://media.fal.run/out.bin",
    recorded: list[dict[str, Any]] | None = None,
) -> httpx.Client:
    status_url = "https://queue.fal.run/requests/req_1/status"
    response_url = "https://queue.fal.run/requests/req_1"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.startswith("https://queue.fal.run/"):
            if recorded is not None:
                recorded.append({"url": url, "body": json.loads(request.content)})
            return httpx.Response(
                200,
                json={"request_id": "req_1", "status_url": status_url, "response_url": response_url},
            )
        if request.method == "GET" and url == status_url:
            return httpx.Response(200, json={"status": "COMPLETED"})
        if request.method == "GET" and url == response_url:
            return httpx.Response(200, json=result_payload)
        if request.method == "GET" and url == download_url and download_bytes is not None:
            return httpx.Response(200, content=download_bytes)
        raise AssertionError(f"unexpected HTTP request: {request.method} {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- Registry & Contract Tests ----------------------------------------------------------------------------------


def test_registry_and_tool_contracts() -> None:
    for name in EXPECTED_TOOLS:
        assert name in TOOLS
        tool = get_tool(name)
        assert isinstance(tool, Tool)
        assert tool.name == name
        assert tool.category in {"video", "audio", "image"}
        assert tool.summary.strip()
        assert tool.inputs
        assert tool.license and "nc" not in tool.license.lower()
        assert "openpose" not in tool.license.lower()
        assert tool.needs_consent is False
        assert tool.needs_rights is False
        jsonschema.Draft7Validator.check_schema(tool.params_schema)

    with pytest.raises(KeyError):
        get_tool("does-not-exist")


# --- 1. video-upscale -------------------------------------------------------------------------------------------


def test_video_upscale_availability_and_validation(
    media_fixtures: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = enh.VideoUpscaleTool()
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None)
    ok, reason = tool.available()
    assert not ok
    assert "VS_REPLICATE_API_TOKEN" in reason

    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    ok, reason = tool.available()
    assert ok and reason == ""
    monkeypatch.setattr(shutil, "which", real_which)

    # Valid input passes.
    tool.validate({"video": media_fixtures["video_small"]}, {"scale": 2, "model": "realesrgan-x4plus"})

    # Rejects missing input, non-video input, invalid scale, bool scale, unknown param.
    with pytest.raises(ToolInputError):
        tool.validate({}, {"scale": 2})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["noisy_wav"]}, {"scale": 2})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"scale": 3})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"scale": True})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"unknown_flag": 1})


def test_video_upscale_run_replicate_and_fal(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_public_dns: None,
) -> None:
    out_bytes = media_fixtures["video_2x"].read_bytes()

    # Replicate path (default when token set)
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    recorded: list[dict[str, Any]] = []
    download_url = "https://replicate.delivery/test/upscaled.mp4"
    http = _replicate_mock(download_url, download_bytes=out_bytes, download_url=download_url, recorded=recorded)
    tool = enh.VideoUpscaleTool(http_client=http)
    res = tool.run({"video": media_fixtures["video_small"]}, {"scale": 2, "face_enhance": True}, tmp_path / "rep")
    assert isinstance(res, ToolOutput)
    assert len(res.files) == 1 and res.files[0].is_file()
    assert res.data["backend"] == "replicate"
    assert res.data["input_resolution"] == [64, 48]
    assert res.data["output_resolution"] == [128, 96]
    assert "BSD-3-Clause" in res.data["license"]
    assert recorded[0]["body"]["input"]["scale"] == 2
    assert recorded[0]["body"]["input"]["face_enhance"] is True
    assert recorded[0]["body"]["input"]["video_path"].startswith("data:video/mp4;base64,")

    # fal.ai path
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "")
    monkeypatch.setenv("VS_FAL_API_KEY", "fal_test")
    get_settings.cache_clear()
    fal_recorded: list[dict[str, Any]] = []
    fal_url = "https://media.fal.run/upscaled.mp4"
    fal_http = _fal_mock(
        {"video": {"url": fal_url}}, download_bytes=out_bytes, download_url=fal_url, recorded=fal_recorded
    )
    fal_tool = enh.VideoUpscaleTool(http_client=fal_http)
    res2 = fal_tool.run({"video": media_fixtures["video_small"]}, {"scale": 2, "backend": "fal"}, tmp_path / "fal")
    assert res2.files[0].is_file()
    assert res2.data["backend"] == "fal"
    assert res2.data["output_resolution"] == [128, 96]
    assert fal_recorded[0]["body"]["scale"] == 2


# --- 2. frame-interpolate ---------------------------------------------------------------------------------------


def test_frame_interpolate_validation(media_fixtures: dict[str, Path]) -> None:
    tool = enh.FrameInterpolateTool()
    tool.validate({"video": media_fixtures["video_small"]}, {"multiplier": 2})
    tool.validate({"video": media_fixtures["video_small"]}, {"target_fps": 30, "slow_motion": 2.0})

    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"multiplier": 2, "target_fps": 30})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"multiplier": 3})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"slow_motion": 0.5})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["video_small"]}, {"target_fps": 500})


def test_frame_interpolate_hosted_and_local_slowmo(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_public_dns: None,
) -> None:
    # Hosted Replicate RIFE
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    recorded: list[dict[str, Any]] = []
    dl_url = "https://replicate.delivery/test/rife.mp4"
    http = _replicate_mock(
        dl_url,
        download_bytes=media_fixtures["video_20fps"].read_bytes(),
        download_url=dl_url,
        recorded=recorded,
    )
    tool = enh.FrameInterpolateTool(http_client=http)
    res = tool.run({"video": media_fixtures["video_small"]}, {"multiplier": 2}, tmp_path / "rep")
    assert res.files[0].is_file()
    assert res.data["backend"] == "replicate"
    assert res.data["output_fps"] == pytest.approx(20.0, abs=1.0)
    assert "MIT" in res.data["license"]
    assert recorded[0]["body"]["input"]["multiplier"] == 2

    # Local CPU FFmpeg minterpolate with 2x slow motion + audio stretched
    res_local = tool.run(
        {"video": media_fixtures["video_small"]},
        {"target_fps": 20, "slow_motion": 2.0, "keep_audio": True, "backend": "local"},
        tmp_path / "local",
    )
    assert res_local.files[0].is_file()
    assert res_local.data["backend"] == "local"
    assert res_local.data["output_fps"] == pytest.approx(20.0, abs=1.0)
    assert res_local.data["output_duration_s"] >= 0.85
    streams = _probe(res_local.files[0])
    assert any(s.get("codec_type") == "video" for s in streams)
    assert any(s.get("codec_type") == "audio" for s in streams)


# --- 3. depth-map -----------------------------------------------------------------------------------------------


def test_depth_map_rejects_noncommercial_models(media_fixtures: dict[str, Path]) -> None:
    tool = enh.DepthMapTool()
    tool.validate({"media": media_fixtures["image"]}, {"model": "depth-anything-v2-small", "colormap": "inferno"})
    tool.validate({"media": media_fixtures["video_small"]}, {"model": "midas-v21-small", "colormap": "grayscale"})

    for forbidden in ("depth-anything-v2-base", "depth-anything-v2-large", "base", "large"):
        with pytest.raises(ToolInputError) as exc_info:
            tool.validate({"media": media_fixtures["image"]}, {"model": forbidden})
        assert "non-commercial" in str(exc_info.value).lower()

    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["image"]}, {"colormap": "rainbow"})


def test_depth_map_image_grayscale_colormap_and_video(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_public_dns: None,
) -> None:
    depth_bytes = media_fixtures["depth_raw"].read_bytes()

    # Image + Replicate + grayscale vs inverted inferno
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    recorded: list[dict[str, Any]] = []
    dl_url = "https://replicate.delivery/test/depth.png"
    http = _replicate_mock(dl_url, download_bytes=depth_bytes, download_url=dl_url, recorded=recorded)
    tool = enh.DepthMapTool(http_client=http)

    res_gray = tool.run({"media": media_fixtures["image"]}, {"colormap": "grayscale"}, tmp_path / "gray")
    assert res_gray.files[0].is_file()
    assert res_gray.data["media_kind"] == "image"
    assert "Apache-2.0" in res_gray.data["license"]
    assert recorded[0]["body"]["input"]["model_size"] == "Small"
    with Image.open(res_gray.files[0]) as im_g:
        assert im_g.mode == "L"
        assert im_g.size == (64, 48)
        assert im_g.getpixel((0, 0)) < im_g.getpixel((63, 0))

    res_col = tool.run(
        {"media": media_fixtures["image"]},
        {"colormap": "inferno", "invert": True},
        tmp_path / "inferno",
    )
    with Image.open(res_col.files[0]) as im_c:
        assert im_c.mode == "RGB"
        # Inverted: left side (was 0 -> now 255) should be brighter than right side (was 255 -> now 0).
        left_rgb = im_c.getpixel((0, 0))
        right_rgb = im_c.getpixel((63, 0))
        assert sum(left_rgb) > sum(right_rgb)

    # Video + fal.ai + viridis
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "")
    monkeypatch.setenv("VS_FAL_API_KEY", "fal_test")
    get_settings.cache_clear()
    fal_url = "https://media.fal.run/depth.png"
    fal_http = _fal_mock({"image": {"url": fal_url}}, download_bytes=depth_bytes, download_url=fal_url)
    vid_tool = enh.DepthMapTool(http_client=fal_http)
    res_vid = vid_tool.run(
        {"media": media_fixtures["video_small"]},
        {"model": "midas-v21-small", "colormap": "viridis", "backend": "fal"},
        tmp_path / "vid",
    )
    assert res_vid.files[0].is_file()
    assert res_vid.files[0].suffix == ".mp4"
    assert res_vid.data["media_kind"] == "video"
    assert res_vid.data["frames_processed"] >= 4
    assert "MIT" in res_vid.data["license"]
    streams = _probe(res_vid.files[0])
    assert any(s.get("codec_type") == "video" for s in streams)


# --- 4. pose-map ------------------------------------------------------------------------------------------------


def _fake_mediapipe_module() -> types.ModuleType:
    """Build a minimal stub of mediapipe.solutions.pose returning 33 synthetic landmarks."""
    mp = types.ModuleType("mediapipe")
    solutions = types.ModuleType("mediapipe.solutions")
    pose_mod = types.ModuleType("mediapipe.solutions.pose")

    class _Lm:
        def __init__(self, x: float, y: float, z: float = 0.0, visibility: float = 0.95) -> None:
            self.x, self.y, self.z, self.visibility = x, y, z, visibility

    class _PoseResult:
        def __init__(self) -> None:
            pts = [_Lm(0.5, 0.15 + 0.02 * i) for i in range(33)]
            pts[11] = _Lm(0.35, 0.35)
            pts[12] = _Lm(0.65, 0.35)
            pts[13] = _Lm(0.25, 0.50)
            pts[14] = _Lm(0.75, 0.50)
            pts[23] = _Lm(0.40, 0.65)
            pts[24] = _Lm(0.60, 0.65)
            self.pose_landmarks = types.SimpleNamespace(landmark=pts)

    class _Pose:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> _Pose:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def process(self, image: np.ndarray) -> _PoseResult:
            return _PoseResult()

    pose_mod.Pose = _Pose  # type: ignore[attr-defined]
    solutions.pose = pose_mod  # type: ignore[attr-defined]
    mp.solutions = solutions  # type: ignore[attr-defined]
    return mp


def test_pose_map_image_local_and_video_hosted(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unavailable when neither mediapipe nor hosted keys exist.
    monkeypatch.setattr(enh, "_module_available", lambda name: False)
    tool = enh.PoseMapTool()
    ok, reason = tool.available()
    assert not ok
    assert "mediapipe" in reason.lower()

    # Validation checks.
    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["image"]}, {"background": "green"})
    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["image"]}, {"model_complexity": 5})

    # Local CPU MediaPipe Pose on image (black canvas overlay + keypoints JSON).
    fake_mp = _fake_mediapipe_module()
    monkeypatch.setitem(sys.modules, "mediapipe", fake_mp)
    monkeypatch.setattr(enh, "_module_available", lambda name: name == "mediapipe")
    ok, _ = tool.available()
    assert ok

    res_img = tool.run(
        {"media": media_fixtures["image"]},
        {"background": "black", "model_complexity": 1},
        tmp_path / "pose_img",
    )
    assert len(res_img.files) == 2
    overlay_path, kp_path = res_img.files
    assert overlay_path.suffix == ".png" and overlay_path.is_file()
    assert kp_path.suffix == ".json" and kp_path.is_file()
    assert res_img.data["backend"] == "local"
    assert res_img.data["frames_detected"] == 1
    assert "Apache-2.0" in res_img.data["license"]

    kp_data = json.loads(kp_path.read_text(encoding="utf-8"))
    assert kp_data["model"] == "mediapipe-pose"
    assert len(kp_data["frames"][0]["landmarks"]) == 33
    assert kp_data["frames"][0]["landmarks"][0]["name"] == "nose"

    with Image.open(overlay_path) as im:
        # Top-left corner is black canvas; skeleton pixels inside are non-black.
        assert im.getpixel((0, 0)) == (0, 0, 0)
        assert np.asarray(im).max() > 0

    # Keypoints-only mode (draw_skeleton=False)
    res_json_only = tool.run(
        {"media": media_fixtures["image"]},
        {"draw_skeleton": False},
        tmp_path / "pose_json_only",
    )
    assert len(res_json_only.files) == 1
    assert res_json_only.files[0].suffix == ".json"
    assert res_json_only.data["overlay_file"] is None

    # Video pose map via stubbed Replicate HTTP
    monkeypatch.setattr(enh, "_module_available", lambda name: False)
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    hosted_landmarks = {
        "landmarks": [
            {"index": 11, "name": "left_shoulder", "x": 0.35, "y": 0.35, "z": 0.0, "visibility": 0.99},
            {"index": 12, "name": "right_shoulder", "x": 0.65, "y": 0.35, "z": 0.0, "visibility": 0.99},
        ]
    }
    http = _replicate_mock(hosted_landmarks)
    vid_tool = enh.PoseMapTool(http_client=http)
    res_vid = vid_tool.run(
        {"media": media_fixtures["video_small"]},
        {"background": "original", "backend": "replicate"},
        tmp_path / "pose_vid",
    )
    assert len(res_vid.files) == 2
    assert res_vid.files[0].suffix == ".mp4" and res_vid.files[0].is_file()
    assert res_vid.files[1].suffix == ".json" and res_vid.files[1].is_file()
    assert res_vid.data["media_kind"] == "video"
    assert res_vid.data["frames_processed"] >= 4
    assert res_vid.data["frames_detected"] == res_vid.data["frames_processed"]
    streams = _probe(res_vid.files[0])
    assert any(s.get("codec_type") == "video" for s in streams)


# --- 5. noise-remove --------------------------------------------------------------------------------------------


def test_noise_remove_validation(media_fixtures: dict[str, Path]) -> None:
    tool = enh.NoiseRemoveTool()
    tool.validate({"media": media_fixtures["noisy_wav"]}, {"strength": 0.8})
    tool.validate({"media": media_fixtures["noisy_video"]}, {"engine": "afftdn", "normalize": True})

    # Rejects image (no audio stream), arnndn without model, invalid strength.
    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["image"]}, {})
    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["noisy_wav"]}, {"engine": "arnndn"})
    with pytest.raises(ToolInputError):
        tool.validate(
            {"media": media_fixtures["noisy_wav"]}, {"engine": "arnndn", "model_path": "/nonexistent/bd.rnnn"}
        )
    with pytest.raises(ToolInputError):
        tool.validate({"media": media_fixtures["noisy_wav"]}, {"strength": 1.5})


def test_noise_remove_local_audio_and_video(media_fixtures: dict[str, Path], tmp_path: Path) -> None:
    tool = enh.NoiseRemoveTool()

    # 1. Local CPU afftdn on noisy WAV.
    res_wav = tool.run({"media": media_fixtures["noisy_wav"]}, {"engine": "afftdn", "strength": 0.9}, tmp_path / "wav")
    assert res_wav.files[0].is_file()
    assert res_wav.files[0].suffix == ".wav"
    assert res_wav.data["engine"] == "afftdn"
    assert res_wav.data["has_video"] is False
    assert res_wav.data["loudness_before_lufs"] is not None
    assert res_wav.data["loudness_after_lufs"] is not None

    # 2. Wrapping studio.audio_fx.cleanup_audio when normalize=True.
    res_norm = tool.run(
        {"media": media_fixtures["noisy_wav"]},
        {"engine": "afftdn", "normalize": True, "speech_eq": True},
        tmp_path / "norm",
    )
    assert res_norm.files[0].is_file()
    assert res_norm.data["normalize"] is True
    assert res_norm.data["loudness_after_lufs"] == pytest.approx(-16.0, abs=2.0)

    # 3. Video file with audio track: preserves video stream and denoises audio.
    res_vid = tool.run(
        {"media": media_fixtures["noisy_video"]},
        {"engine": "afftdn", "strength": 0.85},
        tmp_path / "vid",
    )
    assert res_vid.files[0].is_file()
    assert res_vid.files[0].suffix == ".mp4"
    assert res_vid.data["has_video"] is True
    streams = _probe(res_vid.files[0])
    assert any(s.get("codec_type") == "video" for s in streams)
    assert any(s.get("codec_type") == "audio" for s in streams)


def test_noise_remove_arnndn_and_hosted_deepfilternet(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_public_dns: None,
) -> None:
    # 1. Verify arnndn builds the exact FFmpeg arnndn filter chain when given an RNNoise .rnnn file.
    fake_rnnn = tmp_path / "sh.rnnn"
    fake_rnnn.write_bytes(b"fake-rnnoise-weights")
    captured_cmds: list[list[str]] = []

    from video_studio.studio import audio_fx

    real_audio_ffmpeg = audio_fx._ffmpeg

    def fake_ffmpeg(args: list[str], timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
        if any("loudnorm" in str(a) for a in args):
            return real_audio_ffmpeg(args, timeout)
        captured_cmds.append(list(args))
        # Write a valid WAV to the output path so post-loudness measurement succeeds.
        shutil.copyfile(media_fixtures["clean_wav"], Path(args[-1]))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(enh, "_ffmpeg_has_filter", lambda name: name == "arnndn")
    monkeypatch.setattr(audio_fx, "_ffmpeg", fake_ffmpeg)
    tool = enh.NoiseRemoveTool()
    res_rn = tool.run(
        {"media": media_fixtures["noisy_wav"]},
        {"engine": "arnndn", "model_path": str(fake_rnnn), "strength": 0.75},
        tmp_path / "rn",
    )
    assert res_rn.data["engine"] == "arnndn"
    assert "BSD-3-Clause" in res_rn.data["license"]
    assert captured_cmds and any("arnndn=m=" in part and "mix=0.75" in part for part in captured_cmds[0])


def test_noise_remove_hosted_deepfilternet_on_video(
    media_fixtures: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_public_dns: None,
) -> None:
    monkeypatch.setenv("VS_REPLICATE_API_TOKEN", "r8_test")
    get_settings.cache_clear()
    dl_url = "https://replicate.delivery/test/denoised.wav"
    http = _replicate_mock(dl_url, download_bytes=media_fixtures["clean_wav"].read_bytes(), download_url=dl_url)
    tool = enh.NoiseRemoveTool(http_client=http)
    res = tool.run(
        {"media": media_fixtures["noisy_video"]},
        {"backend": "replicate"},
        tmp_path / "df_rep",
    )
    assert res.files[0].is_file()
    assert res.files[0].suffix == ".mp4"
    assert res.data["engine"] == "deepfilternet"
    assert res.data["backend"] == "replicate"
    assert res.data["has_video"] is True
    assert "MIT" in res.data["license"]
    streams = _probe(res.files[0])
    assert any(s.get("codec_type") == "video" for s in streams)
    assert any(s.get("codec_type") == "audio" for s in streams)


def test_depth_colormap_lut_coverage() -> None:
    """Exercise all supported colormaps on a tiny PIL image."""
    gray = Image.fromarray(np.tile(np.arange(0, 256, 4, dtype=np.uint8), (8, 1)), mode="L")
    for cmap in ("grayscale", "inferno", "viridis", "plasma", "magma", "turbo"):
        out = enh._colorize_depth_image(gray, colormap=cmap, invert=False)
        assert out.size == gray.size
        assert out.mode == ("L" if cmap == "grayscale" else "RGB")
        # Confirm Pillow can encode it cleanly.
        buf = io.BytesIO()
        out.save(buf, format="PNG")
        assert len(buf.getvalue()) > 0
