"""Render a SceneSpec to a video file with headless Chromium (UPS-681).

Pipeline: ``capture.mjs`` (Node + Playwright Chromium) steps a virtual clock one frame at a time and writes each
PNG to stdout as ``uint32 big-endian length + PNG``; this module reads the frames and pipes them into ffmpeg.

Determinism: time, ``Math.random``, ``Date``, timers and CSS/Web Animations are virtual (see ``runtime.js``), so a
frame depends only on its index. WebGL runs on SwiftShader, so no GPU is needed.

Sandbox: scenes are loaded with ``setContent`` under a strict Content-Security-Policy, Chromium's DNS/proxy/WebRTC
stack is blackholed (including loopback), Playwright aborts all non-``data:`` requests and WebSockets, and worker /
socket / beacon / WebRTC constructors are locked down in ``runtime.js``. Vendored libraries are inlined into the
document, so the browser never reads a file from disk.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from video_studio.graphics.scene import TEMPLATE_NAMES, SceneSpec
from video_studio.graphics.video_clock import FrameClockError, verify_scene_video

GRAPHICS_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = GRAPHICS_DIR / "templates"
VENDOR_DIR = GRAPHICS_DIR / "vendor"
CAPTURE_JS = GRAPHICS_DIR / "capture.mjs"
RUNTIME_JS = GRAPHICS_DIR / "runtime.js"
# <repo>/web is where Playwright is declared (web/package.json, @playwright/test). Override with the env var.
PLAYWRIGHT_ENV = "VS_PLAYWRIGHT_MODULE"
CHROMIUM_ENV = "VS_CHROMIUM_EXECUTABLE"
DEFAULT_TIMEOUT_S = 300.0
MAX_TIMEOUT_S = 3600.0
MAX_FRAME_BYTES = 64 * 1024 * 1024
STILL_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}
MAX_STDERR_BYTES = 32 * 1024
_VENDOR_SCRIPT = re.compile(r'<script src="vendor/([A-Za-z0-9._-]+\.js)"></script>')
_VENDOR_STYLE = re.compile(r'<link rel="stylesheet" href="vendor/([A-Za-z0-9._-]+\.css)">')
_VENDOR_FONT_URL = re.compile(r"url\((katex-fonts/[A-Za-z0-9_.-]+\.woff2)\)")
_INIT_PLACEHOLDERS = re.compile(r"__VS_PARAMS__|__VS_TRANSPARENT__|__VS_FPS__")
_SANDBOX_CSP = (
    '<meta http-equiv="Content-Security-Policy" content="'
    "connect-src 'none'; worker-src 'none'; child-src 'none'; "
    "frame-src 'none'; object-src 'none'; form-action 'none'\">"
)
_DOCTYPE_OPEN = re.compile(r"<!doctype(?=[ \t\r\n\f/>])", re.IGNORECASE)
_HTML_OPEN = re.compile(r"<html(?=[ \t\r\n\f/>])", re.IGNORECASE)
_HEAD_OPEN = re.compile(r"<head(?=[ \t\r\n\f/>])", re.IGNORECASE)


class GraphicsRenderError(RuntimeError):
    """A render failed: browser, capture, encoder, or the wall-clock limit."""


@dataclass(frozen=True)
class RenderResult:
    path: Path
    frames: int
    width: int
    height: int
    fps: int


def _playwright_entry() -> Path:
    override = os.environ.get(PLAYWRIGHT_ENV)
    if override:
        return Path(override)
    return GRAPHICS_DIR.parents[2] / "web" / "node_modules" / "@playwright" / "test" / "index.mjs"


def _chromium_executable() -> Path | None:
    """Explicit operator-only override; default remains Playwright's pinned browser."""
    value = os.environ.get(CHROMIUM_ENV, "")
    if not value:
        return None
    path = Path(value)
    try:
        if not path.is_absolute():
            raise ValueError("relative executable path")
        resolved = path.resolve(strict=True)
        # Some shared filesystems report X_OK even when execve rejects a mode-0600 file.
        # Require POSIX execute bits as well as effective access before starting a probe.
        if (
            not resolved.is_file()
            or (os.name == "posix" and not resolved.stat().st_mode & 0o111)
            or not os.access(resolved, os.X_OK)
        ):
            raise ValueError("not an executable file")
        return resolved
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"{CHROMIUM_ENV} must name an absolute executable file") from exc


def _browsers_path() -> str:
    explicit = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if explicit:
        return explicit
    real_home = os.environ.get("HOME", "")
    if real_home:
        for candidate in (
            Path(real_home) / "Library" / "Caches" / "ms-playwright",
            Path(os.environ.get("XDG_CACHE_HOME") or (Path(real_home) / ".cache")) / "ms-playwright",
        ):
            if candidate.is_dir():
                return str(candidate)
    return ""


def _child_env(home_dir: Path | None = None) -> dict[str, str]:
    # Minimal environment: the capture process never sees the parent's secrets or real $HOME.
    safe_home = str(home_dir) if home_dir is not None else tempfile.gettempdir()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": safe_home,
        "TMPDIR": safe_home,
        "LANG": "en_US.UTF-8",
    }
    browsers = _browsers_path()
    if browsers:
        env["PLAYWRIGHT_BROWSERS_PATH"] = browsers
    return env


def _kill_proc_group(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        proc.kill()


def _kill_work_processes(work: Path, parent_pids: tuple[int, ...] = ()) -> None:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return
    needle = os.fsencode(str(work))
    parent_set = set(parent_pids)
    for _ in range(2):
        matched_pids: list[int] = []
        matched_pgids: set[int] = set()
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_parts = (entry / "stat").read_text(encoding="utf-8", errors="replace").split()
                ppid = int(stat_parts[3]) if len(stat_parts) > 3 else -1
                pgid = int(stat_parts[4]) if len(stat_parts) > 4 else -1
                cmdline = (entry / "cmdline").read_bytes()
                environ = (entry / "environ").read_bytes()
            except OSError:
                continue
            if ppid in parent_set or needle in cmdline or needle in environ:
                matched_pids.append(pid)
                if pgid > 1:
                    matched_pgids.add(pgid)
        for pgid in matched_pgids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
        for pid in matched_pids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        alive = False
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_parts = (entry / "stat").read_text(encoding="utf-8", errors="replace").split()
                state = stat_parts[2] if len(stat_parts) > 2 else "Z"
                if state == "Z":
                    continue
                cmdline = (entry / "cmdline").read_bytes()
                environ = (entry / "environ").read_bytes()
            except OSError:
                continue
            if needle in cmdline or needle in environ:
                alive = True
                break
        if not alive:
            break
        time.sleep(0.01)


@functools.lru_cache(maxsize=8)
def _probe_browser(
    node: str,
    entry_str: str,
    entry_mtime_ns: int,
    browsers_path: str,
    executable: str,
    executable_mtime_ns: int,
) -> None:
    # lru_cache stores successful probes. A failed launch must be retried by the next request.
    del entry_mtime_ns, executable_mtime_ns  # cache keys so updated runtimes re-probe
    probe_home = Path(tempfile.mkdtemp(prefix="vs-gfx-probe-"))
    proc: subprocess.Popen[str] | None = None
    try:
        env = _child_env(probe_home)
        if browsers_path:
            env["PLAYWRIGHT_BROWSERS_PATH"] = browsers_path
        command = [node, str(CAPTURE_JS), "--probe", entry_str]
        if executable:
            command.append(executable)
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        _, stderr = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired as exc:
        if proc is not None:
            _kill_proc_group(proc)
            _kill_work_processes(probe_home, (proc.pid,))
            proc.wait()
        raise GraphicsRenderError("Chromium probe timed out") from exc
    finally:
        if proc is not None:
            _kill_proc_group(proc)
            _kill_work_processes(probe_home, (proc.pid,))
        shutil.rmtree(probe_home, ignore_errors=True)
    if proc.returncode != 0:
        lines = stderr.strip().splitlines()
        raise GraphicsRenderError((lines[-1] if lines else "Chromium probe failed")[:300])


def browser_status() -> tuple[bool, str]:
    """(True, "") when Chromium launches and renders a probe page; otherwise (False, reason)."""
    node = shutil.which("node")
    if node is None:
        return False, "node is not on PATH"
    try:
        executable = _chromium_executable()
        executable_mtime = executable.stat().st_mtime_ns if executable is not None else 0
    except (OSError, ValueError) as exc:
        return False, str(exc)
    entry = _playwright_entry()
    if not entry.is_file():
        return False, f"Playwright not found at {entry} (run `pnpm install` in web/)"
    try:
        resolved = entry.resolve()
        _probe_browser(
            node,
            str(resolved),
            resolved.stat().st_mtime_ns,
            _browsers_path(),
            str(executable) if executable is not None else "",
            executable_mtime,
        )
    except (GraphicsRenderError, OSError) as exc:
        return False, str(exc)
    return True, ""


browser_status.cache_clear = _probe_browser.cache_clear  # type: ignore[attr-defined]


def _output_format(spec: SceneSpec, out: Path) -> str:
    suffix = out.suffix
    if suffix in STILL_FORMATS:
        if spec.frame_count != 1:
            raise ValueError("still output requires exactly one frame")
        if spec.transparent and suffix != ".png":
            raise ValueError("transparent still output requires .png")
        return suffix
    if spec.transparent:
        # VP9 alpha is not usable with the local ffmpeg libvpx build (alpha is dropped).
        if suffix != ".mov":
            raise ValueError("transparent video output must be .mov (ProRes 4444); still output .png")
    elif suffix != ".mp4":
        raise ValueError("opaque video output must be .mp4 (H.264); still output .png or .jpg/.jpeg")
    return suffix


def deterministic_timescale(fps: int) -> int:
    """Exact integer MP4/MOV video track timescale divisible by fps (512 ticks/frame)."""
    return fps * 512


def _chunk_ffmpeg_command(ffmpeg: str, spec: SceneSpec, target: Path, *, timeline_bt709: bool = False) -> list[str]:
    """Deterministic all-intra CFR encoder command for lossless concat chunk rendering.

    Each frame is encoded independently (all-intra constant QP for H.264, or ProRes 4444
    for transparent MOV) on a fixed integer timescale (fps * 512) with single-threaded
    deterministic encoding so 1-chunk and N-chunk renders produce pixel-identical decoded
    frames across all frames including chunk seams.
    """
    timescale = deterministic_timescale(spec.fps)
    head = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "image2pipe",
        "-framerate",
        str(spec.fps),
        "-c:v",
        "png",
        "-i",
        "pipe:0",
    ]
    if spec.transparent:
        codec = [
            "-c:v",
            "prores_ks",
            "-profile:v",
            "4444",
            "-pix_fmt",
            "yuva444p10le",
            "-threads",
            "1",
            "-video_track_timescale",
            str(timescale),
        ]
    else:
        codec = [
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-qp",
            "18",
            "-g",
            "1",
            "-bf",
            "0",
            "-threads",
            "1",
            "-x264-params",
            "deterministic=1:no-mbtree=1:rc-lookahead=0:aq-mode=0",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            str(timescale),
            "-movflags",
            "+faststart",
        ]
    if timeline_bt709 and not spec.transparent:
        codec += ["-vf", "scale=out_color_matrix=bt709:out_range=tv", "-colorspace", "bt709", "-color_range", "tv"]
    return [*head, *codec, "-r", str(spec.fps), str(target)]


def _ffmpeg_command(ffmpeg: str, spec: SceneSpec, target: Path, *, timeline_bt709: bool = False) -> list[str]:
    head = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "image2pipe",
        "-framerate",
        str(spec.fps),
        "-c:v",
        "png",
        "-i",
        "pipe:0",
    ]
    if target.suffix in STILL_FORMATS:
        # The browser already emits PNG. Stream-copy preserves its exact bytes and alpha;
        # JPEG is encoded directly from that frame, never via a lossy video intermediate.
        codec = (
            ["-c:v", "copy"]
            if target.suffix == ".png"
            else ["-c:v", "mjpeg", "-q:v", "2", "-pix_fmt", "yuvj444p", "-threads", "1"]
        )
        # image2 update mode treats the staging name literally (including any '%' in it).
        return [*head, *codec, "-frames:v", "1", "-f", "image2", "-update", "1", str(target)]
    if spec.transparent:
        codec = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"]
    else:
        codec = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    if timeline_bt709 and not spec.transparent:
        # The timeline compositor tags the final YUV picture as BT.709. Convert the
        # captured RGB samples with that same matrix before the first H.264 encode.
        codec += ["-vf", "scale=out_color_matrix=bt709:out_range=tv", "-colorspace", "bt709", "-color_range", "tv"]
    return [*head, *codec, "-r", str(spec.fps), str(target)]


def _verify_still(spec: SceneSpec, path: Path) -> None:
    verify_still_image(path, STILL_FORMATS[path.suffix], (spec.width, spec.height), MAX_FRAME_BYTES)


def verify_still_image(path: Path, expected: str, size: tuple[int, int], max_bytes: int) -> None:
    """Check container integrity and decode the single frame before publication or cache reuse."""
    try:
        if not 0 < path.stat().st_size <= max_bytes:
            raise ValueError("invalid still file size")
        with Image.open(path, formats=[expected]) as image:
            if image.format != expected or image.size != size:
                raise ValueError("still format or dimensions do not match scene")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("still output contains multiple frames")
            image.verify()
        with Image.open(path, formats=[expected]) as image:
            image.load()
    except (OSError, SyntaxError, EOFError, ValueError, Image.DecompressionBombError) as exc:
        raise GraphicsRenderError("invalid encoded still artifact") from exc


def _inline_vendor(html: str) -> str:
    def replace(match: re.Match[str]) -> str:
        source = VENDOR_DIR / match.group(1)
        if not source.is_file():
            raise GraphicsRenderError(f"vendored library missing: {match.group(1)}")
        # Keep the library from closing the host script element early.
        body = source.read_text(encoding="utf-8").replace("</script", "<\\/script")
        return f"<script>\n{body}\n</script>"

    def replace_style(match: re.Match[str]) -> str:
        source = VENDOR_DIR / match.group(1)
        if not source.is_file():
            raise GraphicsRenderError(f"vendored stylesheet missing: {match.group(1)}")
        body = source.read_text(encoding="utf-8")
        # Fonts are inlined as data: URIs; the sandbox aborts every other request.
        body = _VENDOR_FONT_URL.sub(lambda m: f'url("{_font_data_uri(m.group(1))}")', body)
        return f"<style>\n{body}\n</style>"

    return _VENDOR_STYLE.sub(replace_style, _VENDOR_SCRIPT.sub(replace, html))


def _font_data_uri(relative: str) -> str:
    source = VENDOR_DIR / relative
    if not source.is_file():
        raise GraphicsRenderError(f"vendored font missing: {relative}")
    return "data:font/woff2;base64," + base64.b64encode(source.read_bytes()).decode("ascii")


def _skip_ws_and_comments(html: str, pos: int) -> int:
    n = len(html)
    while pos < n:
        if html[pos] in " \t\r\n\f\v\ufeff":
            pos += 1
        elif html.startswith("<!--", pos):
            end = html.find("-->", pos + 4)
            if end == -1:
                break
            pos = end + 3
        else:
            break
    return pos


def _scan_doctype_end(html: str, pos: int) -> int:
    n = len(html)
    quote: str | None = None
    while pos < n:
        ch = html[pos]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return pos + 1
        pos += 1
    return -1


def _scan_html_tag_end(html: str, pos: int) -> int:
    # HTML5 start-tag attribute scanner: quotes only delimit an attribute value immediately after '='.
    n = len(html)
    while pos < n:
        ch = html[pos]
        if ch == ">":
            return pos + 1
        if ch == "=":
            pos += 1
            while pos < n and html[pos] in " \t\r\n\f":
                pos += 1
            if pos >= n:
                return -1
            if html[pos] in ('"', "'"):
                quote = html[pos]
                close = html.find(quote, pos + 1)
                if close == -1:
                    return -1
                pos = close + 1
            else:
                while pos < n and html[pos] not in " \t\r\n\f>":
                    pos += 1
            continue
        pos += 1
    return -1


def _find_preamble_insertion(html: str) -> tuple[int, bool]:
    pos = _skip_ws_and_comments(html, 0)
    doctype_match = _DOCTYPE_OPEN.match(html, pos)
    if doctype_match is not None:
        end = _scan_doctype_end(html, doctype_match.end())
        if end != -1:
            pos = _skip_ws_and_comments(html, end)
    html_match = _HTML_OPEN.match(html, pos)
    if html_match is not None:
        end = _scan_html_tag_end(html, html_match.end())
        if end != -1:
            pos = _skip_ws_and_comments(html, end)
    head_match = _HEAD_OPEN.match(html, pos)
    if head_match is not None:
        end = _scan_html_tag_end(html, head_match.end())
        if end != -1:
            return end, True
    return pos, False


def _inject_sandbox_csp(html: str, *, head_extra: str = "") -> str:
    html = html.lstrip("\ufeff")
    pos, has_head = _find_preamble_insertion(html)
    payload = f"{_SANDBOX_CSP}{head_extra}"
    if has_head:
        return f"{html[:pos]}{payload}{html[pos:]}"
    return f"{html[:pos]}<head>{payload}</head>{html[pos:]}"


def _document(spec: SceneSpec) -> str:
    if spec.html is not None:
        raw = spec.html
    elif spec.template == "filmstyles":
        from video_studio.graphics.templates import filmstyles

        raw = filmstyles.render_document(spec)
    elif spec.template == "pixelfx":
        from video_studio.graphics.templates import pixelfx

        raw = pixelfx.render_document(spec)
    elif spec.template == "kinetic_text":
        from video_studio.graphics.templates import kinetic_text

        raw = kinetic_text.render_document(spec)
    elif spec.template == "diagram":
        from video_studio.graphics.templates import diagram

        raw = diagram.render_document(spec)
    else:
        assert spec.template in TEMPLATE_NAMES
        raw = _inline_vendor((TEMPLATE_DIR / f"{spec.template}.html").read_text(encoding="utf-8"))
    init_body = _init_script(spec).replace("</script", "<\\/script")
    return _inject_sandbox_csp(raw, head_extra=f"<script>\n{init_body}\n</script>")


def _init_script(spec: SceneSpec) -> str:
    replacements = {
        "__VS_PARAMS__": json.dumps(spec.params, sort_keys=True).replace("<", "\\u003c"),
        "__VS_TRANSPARENT__": "true" if spec.transparent else "false",
        "__VS_FPS__": str(spec.fps),
    }
    return _INIT_PLACEHOLDERS.sub(lambda m: replacements[m.group(0)], RUNTIME_JS.read_text(encoding="utf-8"))


def _read_exact(stream, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("capture process closed its frame stream early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _pipe_frames(capture_stream, encoder_stream, frames: int) -> None:
    """Forward exactly the promised frames; reject any trailing capture bytes.

    The caller's watchdog bounds the final EOF read as well as frame reads.
    Reading before waiting for the capture child avoids a full-pipe deadlock.
    """
    for _ in range(frames):
        (size,) = struct.unpack(">I", _read_exact(capture_stream, 4))
        if not 0 < size <= MAX_FRAME_BYTES:
            raise GraphicsRenderError(f"invalid frame size {size}")
        encoder_stream.write(_read_exact(capture_stream, size))
    if capture_stream.read(1):
        raise GraphicsRenderError("capture emitted trailing bytes after expected frames")


def _drain(stream, sink: list[bytes], *, max_bytes: int = MAX_STDERR_BYTES) -> threading.Thread:
    def reader() -> None:
        tail = bytearray()
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                tail.extend(chunk)
                if len(tail) > max_bytes:
                    del tail[:-max_bytes]
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                stream.close()
            sink.append(bytes(tail))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return thread


def _start_render_processes(
    encoder_cmd: list[str], capture_cmd: list[str], child_env: dict[str, str]
) -> tuple[subprocess.Popen, subprocess.Popen]:
    """Start the render pair, reaping the encoder if capture cannot start."""
    try:
        encoder = subprocess.Popen(
            encoder_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise GraphicsRenderError(f"could not start ffmpeg: {exc}") from exc
    try:
        capture = subprocess.Popen(
            capture_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            start_new_session=True,
        )
    except BaseException as exc:
        _kill_proc_group(encoder)
        try:
            encoder.wait()
        finally:
            for pipe in (encoder.stdin, encoder.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError, ValueError):
                        pipe.close()
        if isinstance(exc, OSError):
            raise GraphicsRenderError(f"could not start capture: {exc}") from exc
        raise
    return encoder, capture


def render_scene(
    spec: SceneSpec,
    out_path: Path,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    timeline_bt709: bool = False,
    start_frame: int = 0,
    frame_count: int | None = None,
    deterministic_chunks: bool = False,
    skip_probe: bool = False,
) -> RenderResult:
    """Render a scene (or integer frame range) to video, or a one-frame scene to PNG/JPEG, atomically.

    PNG preserves the captured bytes; JPEG requires an opaque capture. All
    formats use the same virtual-time capture loop and process cleanup.
    """
    out = Path(out_path)
    total_frames = spec.frame_count
    if type(start_frame) is not int or not 0 <= start_frame < total_frames:
        raise ValueError(f"start_frame must be an integer in [0, {total_frames})")
    frames = total_frames - start_frame if frame_count is None else frame_count
    if type(frames) is not int or not 1 <= frames <= total_frames - start_frame:
        raise ValueError(f"frame_count must be an integer in [1, {total_frames - start_frame}]")
    if out.suffix in STILL_FORMATS and (start_frame != 0 or frames != 1):
        raise ValueError("still output requires exactly one frame")
    output_format = _output_format(spec, out)
    if not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be in (0, {MAX_TIMEOUT_S:g}]")
    if output_format not in STILL_FORMATS and shutil.which("ffprobe") is None:
        raise GraphicsRenderError("ffprobe is required to verify encoded scene video")
    if not skip_probe:
        ok, reason = browser_status()
        if not ok:
            raise GraphicsRenderError(f"Chromium unavailable: {reason}")
    node = shutil.which("node")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or node is None:
        raise GraphicsRenderError("ffmpeg and node are required")

    # Operator-selected binary is supplied to the existing capture process, not scene data.
    executable = _chromium_executable()
    out.parent.mkdir(parents=True, exist_ok=True)
    # Unique per-invocation staging file next to output so concurrent renders never collide and rename stays atomic.
    fd, staging_raw = tempfile.mkstemp(prefix=f".{out.stem}.", suffix=f".partial{out.suffix}", dir=out.parent)
    os.close(fd)
    staging = Path(staging_raw)
    work = Path(tempfile.mkdtemp(prefix="vs-graphics-"))
    try:
        child_home = work / "home"
        child_home.mkdir()
        config = work / "config.json"
        config.write_text(
            json.dumps(
                {
                    "html": _document(spec),
                    "initScript": _init_script(spec),
                    "width": spec.width,
                    "height": spec.height,
                    "fps": spec.fps,
                    "frames": frames,
                    "startFrame": start_frame,
                    "frameCount": frames,
                    "transparent": spec.transparent,
                    "timeoutMs": int(timeout_s * 1000),
                    "playwright": str(_playwright_entry().resolve()),
                    "chromiumExecutable": str(executable) if executable is not None else None,
                    "workDir": str(work),
                }
            ),
            encoding="utf-8",
        )
        encoder_cmd = (
            _chunk_ffmpeg_command(ffmpeg, spec, staging, timeline_bt709=timeline_bt709)
            if deterministic_chunks and output_format not in STILL_FORMATS
            else _ffmpeg_command(ffmpeg, spec, staging, timeline_bt709=timeline_bt709)
        )
        encoder, capture = _start_render_processes(
            encoder_cmd,
            [node, str(CAPTURE_JS), str(config)],
            _child_env(child_home),
        )
        capture_err: list[bytes] = []
        encoder_err: list[bytes] = []
        capture_drain = _drain(capture.stderr, capture_err)
        encoder_drain = _drain(encoder.stderr, encoder_err)

        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            _kill_work_processes(work, (capture.pid, encoder.pid))
            for proc in (capture, encoder):
                _kill_proc_group(proc)

        deadline = time.monotonic() + timeout_s
        watchdog = threading.Timer(timeout_s, expire)
        watchdog.start()
        stream_exc: Exception | None = None
        frame_err: GraphicsRenderError | None = None
        try:
            assert capture.stdout is not None and encoder.stdin is not None
            _pipe_frames(capture.stdout, encoder.stdin, frames)
            encoder.stdin.close()
            capture.wait()
            encoder.wait()
        except GraphicsRenderError as exc:
            frame_err = exc
        except (OSError, EOFError, struct.error) as exc:
            stream_exc = exc
        finally:
            watchdog.cancel()
            _kill_work_processes(work, (capture.pid, encoder.pid))
            for proc in (capture, encoder):
                _kill_proc_group(proc)
            if encoder.stdin is not None:
                with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                    encoder.stdin.close()
            if capture.stdout is not None:
                with contextlib.suppress(OSError, ValueError):
                    capture.stdout.close()
            capture.wait()
            encoder.wait()
            _kill_work_processes(work, (capture.pid, encoder.pid))
            capture_drain.join(timeout=2.0)
            encoder_drain.join(timeout=2.0)

        if frame_err is not None:
            raise frame_err
        if timed_out.is_set() or capture.returncode == 3:
            raise GraphicsRenderError(f"render exceeded {timeout_s:g}s wall-clock limit") from stream_exc
        if capture.returncode != 0:
            detail = b"".join(capture_err).decode(errors="replace")[-500:].strip()
            raise GraphicsRenderError(f"capture exited {capture.returncode}: {detail}") from stream_exc
        if stream_exc is not None:
            detail = b"".join(capture_err).decode(errors="replace")[-500:].strip()
            raise GraphicsRenderError(f"render failed: {stream_exc}; capture: {detail}") from stream_exc
        if encoder.returncode != 0:
            detail = b"".join(encoder_err).decode(errors="replace")[-500:].strip()
            raise GraphicsRenderError(f"ffmpeg exited {encoder.returncode}: {detail}")

        if output_format in STILL_FORMATS:
            _verify_still(spec, staging)
        else:
            verify_spec = spec if frames == total_frames else spec.model_copy(update={"duration_s": frames / spec.fps})
            try:
                verify_scene_video(staging, verify_spec, timeout_s=max(0.0, deadline - time.monotonic()))
            except FrameClockError as exc:
                if isinstance(exc.__cause__, subprocess.TimeoutExpired):
                    raise GraphicsRenderError(f"render exceeded {timeout_s:g}s wall-clock limit") from exc
                raise GraphicsRenderError("invalid encoded scene video") from exc
        os.replace(staging, out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        staging.unlink(missing_ok=True)
    return RenderResult(path=out, frames=frames, width=spec.width, height=spec.height, fps=spec.fps)
