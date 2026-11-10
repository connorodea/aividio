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

from video_studio.graphics.scene import TEMPLATE_NAMES, SceneSpec

GRAPHICS_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = GRAPHICS_DIR / "templates"
VENDOR_DIR = GRAPHICS_DIR / "vendor"
CAPTURE_JS = GRAPHICS_DIR / "capture.mjs"
RUNTIME_JS = GRAPHICS_DIR / "runtime.js"
# <repo>/web is where Playwright is declared (web/package.json, @playwright/test). Override with the env var.
PLAYWRIGHT_ENV = "VS_PLAYWRIGHT_MODULE"
DEFAULT_TIMEOUT_S = 300.0
MAX_TIMEOUT_S = 3600.0
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_STDERR_BYTES = 32 * 1024
_VENDOR_SCRIPT = re.compile(r'<script src="vendor/([A-Za-z0-9._-]+\.js)"></script>')
_INIT_PLACEHOLDERS = re.compile(r"__VS_PARAMS__|__VS_TRANSPARENT__")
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
def _probe_browser(node: str, entry_str: str, entry_mtime_ns: int, browsers_path: str) -> tuple[bool, str]:
    del entry_mtime_ns  # part of the cache key so updated modules re-probe
    probe_home = Path(tempfile.mkdtemp(prefix="vs-gfx-probe-"))
    proc: subprocess.Popen[str] | None = None
    try:
        env = _child_env(probe_home)
        if browsers_path:
            env["PLAYWRIGHT_BROWSERS_PATH"] = browsers_path
        proc = subprocess.Popen(
            [node, str(CAPTURE_JS), "--probe", entry_str],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        _, stderr = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        if proc is not None:
            _kill_proc_group(proc)
            _kill_work_processes(probe_home, (proc.pid,))
            proc.wait()
        return False, "Chromium probe timed out"
    finally:
        if proc is not None:
            _kill_proc_group(proc)
            _kill_work_processes(probe_home, (proc.pid,))
        shutil.rmtree(probe_home, ignore_errors=True)
    if proc.returncode != 0:
        lines = stderr.strip().splitlines()
        return False, (lines[-1] if lines else "Chromium probe failed")[:300]
    return True, ""


def browser_status() -> tuple[bool, str]:
    """(True, "") when Chromium launches and renders a probe page; otherwise (False, reason)."""
    node = shutil.which("node")
    if node is None:
        return False, "node is not on PATH"
    entry = _playwright_entry()
    if not entry.is_file():
        return False, f"Playwright not found at {entry} (run `pnpm install` in web/)"
    resolved = entry.resolve()
    return _probe_browser(node, str(resolved), resolved.stat().st_mtime_ns, _browsers_path())


browser_status.cache_clear = _probe_browser.cache_clear  # type: ignore[attr-defined]


def _output_format(spec: SceneSpec, out: Path) -> str:
    if spec.transparent:
        # VP9 alpha is not usable with the local ffmpeg libvpx build (alpha is dropped), so only ProRes 4444 is offered.
        if out.suffix != ".mov":
            raise ValueError("transparent output must be .mov (ProRes 4444)")
    elif out.suffix != ".mp4":
        raise ValueError("opaque output must be .mp4 (H.264)")
    return out.suffix


def _ffmpeg_command(ffmpeg: str, spec: SceneSpec, target: Path) -> list[str]:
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
        codec = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"]
    else:
        codec = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    return [*head, *codec, "-r", str(spec.fps), str(target)]


def _inline_vendor(html: str) -> str:
    def replace(match: re.Match[str]) -> str:
        source = VENDOR_DIR / match.group(1)
        if not source.is_file():
            raise GraphicsRenderError(f"vendored library missing: {match.group(1)}")
        # Keep the library from closing the host script element early.
        body = source.read_text(encoding="utf-8").replace("</script", "<\\/script")
        return f"<script>\n{body}\n</script>"

    return _VENDOR_SCRIPT.sub(replace, html)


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
    else:
        assert spec.template in TEMPLATE_NAMES
        raw = _inline_vendor((TEMPLATE_DIR / f"{spec.template}.html").read_text(encoding="utf-8"))
    init_body = _init_script(spec).replace("</script", "<\\/script")
    return _inject_sandbox_csp(raw, head_extra=f"<script>\n{init_body}\n</script>")


def _init_script(spec: SceneSpec) -> str:
    replacements = {
        "__VS_PARAMS__": json.dumps(spec.params, sort_keys=True).replace("</script", "<\\/script"),
        "__VS_TRANSPARENT__": "true" if spec.transparent else "false",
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


def render_scene(spec: SceneSpec, out_path: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> RenderResult:
    """Render ``spec`` to ``out_path``. Output is written atomically (unique temp file, then rename)."""
    out = Path(out_path)
    _output_format(spec, out)
    if not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be in (0, {MAX_TIMEOUT_S:g}]")
    ok, reason = browser_status()
    if not ok:
        raise GraphicsRenderError(f"Chromium unavailable: {reason}")
    node = shutil.which("node")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or node is None:
        raise GraphicsRenderError("ffmpeg and node are required")

    frames = spec.frame_count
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
                    "transparent": spec.transparent,
                    "timeoutMs": int(timeout_s * 1000),
                    "playwright": str(_playwright_entry()),
                    "workDir": str(work),
                }
            ),
            encoding="utf-8",
        )
        encoder = subprocess.Popen(
            _ffmpeg_command(ffmpeg, spec, staging),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        capture = subprocess.Popen(
            [node, str(CAPTURE_JS), str(config)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_child_env(child_home),
            start_new_session=True,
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

        watchdog = threading.Timer(timeout_s, expire)
        watchdog.start()
        stream_exc: Exception | None = None
        frame_err: GraphicsRenderError | None = None
        try:
            assert capture.stdout is not None and encoder.stdin is not None
            for _ in range(frames):
                (size,) = struct.unpack(">I", _read_exact(capture.stdout, 4))
                if not 0 < size <= MAX_FRAME_BYTES:
                    frame_err = GraphicsRenderError(f"invalid frame size {size}")
                    break
                encoder.stdin.write(_read_exact(capture.stdout, size))
            if frame_err is None:
                encoder.stdin.close()
                capture.wait()
                encoder.wait()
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

        os.replace(staging, out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        staging.unlink(missing_ok=True)
    return RenderResult(path=out, frames=frames, width=spec.width, height=spec.height, fps=spec.fps)
