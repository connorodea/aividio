"""Fast offline `graphics.render.render_scene` stub for film workflow tests (real ffmpeg MP4 / PIL PNG)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from PIL import Image

from video_studio.graphics.render import RenderResult
from video_studio.graphics.scene import SceneSpec


def make_render_scene_stub(recorded: list[tuple[SceneSpec, Path]]):
    """Return a drop-in replacement for `video_studio.graphics.render.render_scene` that validates `SceneSpec`
    and writes real PNG stills or real H.264 MP4 clips (so ffmpeg muxing, xstack, and ffprobe run for real)."""

    def _stub(spec: SceneSpec, out_path: Path, *, timeout_s: float = 300.0, timeline_bt709: bool = False):
        del timeout_s, timeline_bt709
        assert isinstance(spec, SceneSpec)
        assert spec.html is not None and "window.__vsSeek" in spec.html
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        recorded.append((spec, out))

        if out.suffix.lower() in (".png", ".jpg", ".jpeg"):
            Image.new("RGB", (spec.width, spec.height), (22, 30, 48)).save(out)
        else:
            ffmpeg = shutil.which("ffmpeg")
            assert ffmpeg is not None, "ffmpeg required for film test stub"
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=#162030:s={spec.width}x{spec.height}:r={spec.fps}:d={spec.duration_s:.3f}",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-preset",
                    "ultrafast",
                    str(out),
                ],
                check=True,
                capture_output=True,
            )
        return RenderResult(path=out, frames=spec.frame_count, width=spec.width, height=spec.height, fps=spec.fps)

    return _stub
