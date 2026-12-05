"""Still exports through the existing graphics capture/encoder, without video roundtrips."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys

import pytest
from PIL import Image

from video_studio.graphics import render as graphics
from video_studio.graphics.creative_spec import CreativeSpec, compile_scene
from video_studio.graphics.scene import SceneSpec


def _scene(*, transparent=False, frames=1):
    return SceneSpec(html="<p>test</p>", width=64, height=64, fps=12, duration_s=frames / 12, transparent=transparent)


@pytest.mark.parametrize("suffix", [".png", ".jpg", ".jpeg"])
def test_still_format_requires_single_frame(tmp_path, suffix, monkeypatch):
    def fail_launch():
        pytest.fail("invalid still must be rejected before browser launch")

    monkeypatch.setattr(graphics, "browser_status", fail_launch)
    with pytest.raises(ValueError, match="exactly one frame"):
        graphics.render_scene(_scene(frames=2), tmp_path / ("still" + suffix))


@pytest.mark.parametrize("suffix", [".jpg", ".jpeg"])
def test_jpeg_refuses_transparent_capture(tmp_path, suffix):
    with pytest.raises(ValueError, match="transparent"):
        graphics.render_scene(_scene(transparent=True), tmp_path / ("still" + suffix))


def _png(mode="RGBA", color=(255, 0, 0, 127)):
    buffer = io.BytesIO()
    Image.new(mode, (64, 64), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("suffix", [".png", ".jpg", ".jpeg"])
def test_real_encoder_still_output(tmp_path, suffix):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg unavailable")
    alpha = suffix == ".png"
    scene = _scene(transparent=alpha)
    source = _png() if alpha else _png("RGB", (255, 0, 0))
    first = tmp_path / ("literal%06d" + suffix)
    second = tmp_path / ("repeat" + suffix)
    for out in (first, second):
        subprocess.run(
            graphics._ffmpeg_command(ffmpeg, scene, out), input=source, check=True, capture_output=True, timeout=30
        )
        graphics._verify_still(scene, out)
        with Image.open(out) as image:
            assert image.size == (64, 64)
            if alpha:
                assert image.getpixel((0, 0)) == (255, 0, 0, 127)
            else:
                assert image.mode == "RGB"
                r, g, b = image.getpixel((0, 0))
                assert r > 245 and g < 10 and b < 10
    assert first.read_bytes() == second.read_bytes()
    if alpha:
        assert first.read_bytes() == source


@pytest.mark.parametrize("failure", ["empty", "truncated", "wrong_dimensions", "wrong_format", "animated"])
def test_verify_still_refuses_invalid_artifact(tmp_path, failure):
    target = tmp_path / "invalid.png"
    if failure == "empty":
        target.write_bytes(b"")
    elif failure == "truncated":
        target.write_bytes(_png()[:32])
    elif failure == "wrong_dimensions":
        Image.new("RGB", (32, 32)).save(target, format="PNG")
    elif failure == "wrong_format":
        Image.new("RGB", (64, 64)).save(target, format="JPEG")
    else:
        first = Image.new("RGB", (64, 64), "red")
        first.save(
            target, format="PNG", save_all=True, append_images=[Image.new("RGB", (64, 64), "blue")], duration=100
        )
    with pytest.raises(graphics.GraphicsRenderError, match="invalid encoded still artifact"):
        graphics._verify_still(_scene(), target)


def _composition():
    return CreativeSpec.model_validate(
        {
            "width": 64,
            "height": 64,
            "fps": 12,
            "frame_count": 12,
            "background": "#00000000",
            "layers": [
                {
                    "kind": "rectangle",
                    "id": "box",
                    "width": 12,
                    "height": 12,
                    "color": "#FF0000",
                    "end_frame": 12,
                    "keyframes": [{"frame": 0, "y": 10}, {"frame": 11, "x": 48, "y": 10}],
                }
            ],
        }
    )


def test_creative_alpha_is_explicit_and_still_only():
    spec = _composition()
    assert compile_scene(spec, still_frame=6).transparent is False
    assert compile_scene(spec, still_frame=6, transparent=True).transparent is True
    with pytest.raises(ValueError, match="transparent"):
        compile_scene(spec, transparent=True)
    with pytest.raises(ValueError, match="transparent"):
        compile_scene(spec, still_frame=6, transparent="true")


@pytest.mark.render
def test_real_creative_png_and_jpeg_selected_frame(tmp_path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")
    ok, reason = graphics.browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    spec = _composition()
    for name in ("first.png", "repeat.png", "still.jpg"):
        png = name.endswith(".png")
        scene = compile_scene(spec, still_frame=6, transparent=png)
        path = tmp_path / name
        result = graphics.render_scene(scene, path, timeout_s=60)
        assert result.frames == 1
        with Image.open(path) as image:
            assert image.size == (64, 64)
            if png:
                assert image.convert("RGBA").getpixel((0, 0))[3] == 0
                assert image.convert("RGBA").getpixel((31, 15)) == (255, 0, 0, 255)
            else:
                r, g, b = image.convert("RGB").getpixel((31, 15))
                assert r > 230 and g < 25 and b < 25
                assert min(image.convert("RGB").getpixel((0, 0))) > 245
    assert (tmp_path / "first.png").read_bytes() == (tmp_path / "repeat.png").read_bytes()


@pytest.mark.render
@pytest.mark.parametrize("failure", ["damaged_packet", "short_video", "wrong_canvas", "wrong_codec"])
def test_invalid_motion_preserves_published_output(tmp_path, monkeypatch, chromium, failure):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")
    spec = _scene(frames=3)
    fixture = tmp_path / "fixture.mp4"
    size = "32x64" if failure == "wrong_canvas" else "64x64"
    count = "2" if failure == "short_video" else "3"
    codec = "mpeg4" if failure == "wrong_codec" else "libx264"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={size}:r=12",
            "-frames:v",
            count,
            "-c:v",
            codec,
            "-threads",
            "1",
            str(fixture),
        ],
        check=True,
        timeout=30,
    )
    if failure == "damaged_packet":
        packet = json.loads(
            subprocess.check_output(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_packets",
                    "-show_entries",
                    "packet=pos,size",
                    "-of",
                    "json",
                    str(fixture),
                ],
                timeout=30,
            )
        )["packets"][-1]
        with fixture.open("r+b") as handle:
            handle.seek(int(packet["pos"]))
            handle.write(bytes([255]) * int(packet["size"]))

    # Keep the real capture, framing, process cleanup and publication. Substitute only
    # an encoder that exits successfully after leaving the bad movie in staging.
    def encoder(_ffmpeg, _spec, staging, *, timeline_bt709=False):
        assert timeline_bt709 is False
        script = "import shutil,sys; sys.stdin.buffer.read(); shutil.copyfile(sys.argv[1], sys.argv[2])"
        return [sys.executable, "-c", script, str(fixture), str(staging)]

    monkeypatch.setattr(graphics, "_ffmpeg_command", encoder)
    target = tmp_path / "published.mp4"
    target.write_bytes(b"previous version")
    with pytest.raises(graphics.GraphicsRenderError, match="invalid encoded scene video"):
        graphics.render_scene(spec, target, timeout_s=30)
    assert target.read_bytes() == b"previous version"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fixture.mp4", "published.mp4"]
