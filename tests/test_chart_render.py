"""Render regressions for the existing D3 template's typed binding."""

import shutil
import subprocess

import pytest
from PIL import Image

from video_studio.graphics import render as graphics
from video_studio.graphics.chart_spec import BarChartData, BarChartTemplate, compile_bar_chart


def _spec(label="A"):
    template = BarChartTemplate(
        width=640,
        height=360,
        fps=12,
        frame_count=12,
        animation_frames=11,
        bar_color="#ff0000",
    )
    data = BarChartData.model_validate({"points": [{"label": label, "value": 10}]})
    return template, data


def test_template_params_cannot_close_runtime_script():
    template, data = _spec("</ScRiPt><script>")
    script = graphics._init_script(compile_bar_chart(template, data))
    assert "</ScRiPt>" not in script
    assert r"\u003c/ScRiPt>\u003cscript>" in script


@pytest.mark.render
def test_chart_selected_png_matches_motion_samples(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg unavailable")
    ok, reason = graphics.browser_status()
    if not ok:
        pytest.skip(f"Chromium unavailable: {reason}")
    template, data = _spec()
    path = tmp_path / "chart.mp4"
    assert graphics.render_scene(compile_bar_chart(template, data), path, timeout_s=90).frames == 12
    frames = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            r"select=eq(n\,0)+eq(n\,5)+eq(n\,11)",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout
    stride = 640 * 360 * 3
    assert len(frames) == 3 * stride
    for i, frame in enumerate((0, 5, 11)):
        out = tmp_path / f"chart-{frame}.png"
        assert (
            graphics.render_scene(compile_bar_chart(template, data, still_frame=frame), out, timeout_s=60).frames == 1
        )
        with Image.open(out) as image:
            rgb = image.convert("RGB")
            for y, expected in ((60, frame == 11), (200, frame != 0)):
                pixel = rgb.getpixel((332, y))
                assert pixel == ((255, 0, 0) if expected else (11, 16, 32))
                start = i * stride + (y * 640 + 332) * 3
                assert all(abs(a - b) < 25 for a, b in zip(pixel, frames[start : start + 3], strict=True))
    repeat = tmp_path / "repeat.png"
    graphics.render_scene(compile_bar_chart(template, data, still_frame=11), repeat, timeout_s=60)
    assert repeat.read_bytes() == (tmp_path / "chart-11.png").read_bytes()
