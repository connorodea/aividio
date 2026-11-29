"""Capture a composed SVG still with the graphics renderer."""

import contextlib
import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from PIL import Image

from video_studio.graphics import render as graphics
from video_studio.illustrate.build import validate_canvas

MAX_PNG_BYTES = 32 * 1024 * 1024
_STILL_CSP = "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"


def valid_png(path: Path, width: int, height: int, max_bytes: int) -> bool:
    try:
        if path.stat().st_size > max_bytes:
            return False
        with Image.open(path, formats=["PNG"]) as image:
            if image.size != (width, height):
                return False
            image.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return False
    return True


def _capture_still(node: str, config: Path, home: Path, deadline: float, timeout_s: float) -> None:
    try:
        with subprocess.Popen(
            [node, str(graphics.CAPTURE_JS), str(config)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=graphics._child_env(home),
            start_new_session=True,
        ) as proc:
            errors: list[bytes] = []
            drain = graphics._drain(proc.stderr, errors)
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if proc.poll() is None:
                    # Give Node's exit handler a chance to kill Playwright's detached browser group.
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        graphics._kill_proc_group(proc)
                        proc.wait()
                if proc.returncode != 0:
                    graphics._kill_work_processes(config.parent, (proc.pid,))
                drain.join(timeout=0.5)
            if proc.returncode == 3:
                raise TimeoutError(f"SVG capture exceeded {timeout_s:g}s wall-clock limit")
            if proc.returncode != 0:
                detail = b"".join(errors).decode(errors="replace").strip()[-1500:]
                raise graphics.GraphicsRenderError(f"SVG capture exited {proc.returncode}: {detail}")
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"SVG capture exceeded {timeout_s:g}s wall-clock limit") from exc


def rasterize_svg(
    svg: str,
    out_png: Path,
    *,
    width: int,
    height: int,
    timeout_s: float = 30,
    max_bytes: int = MAX_PNG_BYTES,
) -> Path:
    """Write a composed, sanitized scene to a PNG atomically."""
    validate_canvas(width, height)
    if not 0 < timeout_s <= graphics.MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be in (0, {graphics.MAX_TIMEOUT_S:g}]")
    if type(max_bytes) is not int or not 0 < max_bytes <= MAX_PNG_BYTES:
        raise ValueError(f"max_bytes must be an integer in (0, {MAX_PNG_BYTES}]")
    deadline = time.monotonic() + timeout_s
    node = shutil.which("node")
    entry = graphics._playwright_entry().resolve()
    if node is None or not entry.is_file():
        raise graphics.GraphicsRenderError(f"Chromium capture requires node and Playwright at {entry}")
    executable = graphics._chromium_executable()

    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    html = (
        "<!doctype html><html><head><style>body{margin:0}svg{display:block}</style></head>"
        f"<body>{svg}</body></html>"
    )
    with tempfile.TemporaryDirectory(prefix="vs-doodle-") as work_dir:
        work = Path(work_dir)
        home = work / "home"
        home.mkdir()
        with tempfile.TemporaryDirectory(prefix=".doodle-", dir=out_png.parent) as staging_dir:
            staging = (Path(staging_dir) / "scene.png").resolve()
            config = work / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "html": graphics._inject_sandbox_csp(html, head_extra=_STILL_CSP),
                        "width": width,
                        "height": height,
                        # Python owns the wall-clock deadline, including browser startup and shutdown.
                        "timeoutMs": math.ceil(timeout_s * 1000) + 1000,
                        "playwright": str(entry),
                        "chromiumExecutable": str(executable) if executable is not None else None,
                        "workDir": str(work),
                        "still": {"path": str(staging), "maxBytes": max_bytes},
                    }
                ),
                encoding="utf-8",
            )
            _capture_still(node, config, home, deadline, timeout_s)
            if not valid_png(staging, width, height, max_bytes):
                raise graphics.GraphicsRenderError("Chromium returned an invalid SVG screenshot")
            staging.replace(out_png)
    return out_png
