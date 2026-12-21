"""Deterministic headless renderer for HTML / WebGL / D3 scenes (UPS-681 slice 1).

Browser tests need Chromium from the Playwright package in web/ (pnpm install there). They skip with a
reason only when that Chromium cannot launch.
"""

from __future__ import annotations

import base64
import gc
import hashlib
import io
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.graphics import render as render_mod
from video_studio.graphics.render import GraphicsRenderError, browser_status, render_scene
from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")


def _spec(**overrides) -> SceneSpec:
    base = {"template": "bar_chart_d3", "params": {"values": [3, 7, 5, 9], "labels": ["a", "b", "c", "d"]}}
    base.update({"width": 640, "height": 360, "fps": 30, "duration_s": 2.0})
    base.update(overrides)
    return SceneSpec(**base)


def _probe(path: Path) -> dict:
    out = subprocess.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,nb_read_frames",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)["streams"][0]


def _framemd5(path: Path) -> list[str]:
    out = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.rsplit(",", 1)[-1].strip() for line in out.stdout.splitlines() if line and not line.startswith("#")]


# --- SceneSpec validation (no browser) -------------------------------------------------------------------------


def test_scene_spec_accepts_html_scene():
    spec = SceneSpec(html="<p>hi</p>", width=640, height=360, fps=30, duration_s=2)
    assert spec.html == "<p>hi</p>" and spec.template is None and spec.transparent is False


def test_scene_spec_accepts_template_with_params():
    spec = SceneSpec(template="counter", params={"to": 1000}, width=640, height=360, fps=30, duration_s=2)
    assert spec.template == "counter" and spec.params == {"to": 1000}


def test_scene_spec_accepts_limits_exactly():
    spec = SceneSpec(
        html="<p>x</p>",
        width=MAX_WIDTH,
        height=MAX_HEIGHT,
        fps=MAX_FPS,
        duration_s=MAX_DURATION_S,
    )
    assert (spec.width, spec.height, spec.fps, spec.duration_s) == (3840, 2160, 60, 120)


@pytest.mark.parametrize(
    "overrides",
    [
        {"width": 3842},
        {"height": 2162},
        {"fps": 61},
        {"duration_s": 120.5},
        {"width": 0},
        {"height": 0},
        {"fps": 0},
        {"duration_s": 0},
        {"duration_s": -1},
        {"width": 641},  # yuv420p needs even dimensions
        {"height": 361},
    ],
)
def test_scene_spec_rejects_out_of_limit_values(overrides):
    base = {"html": "<p>x</p>", "width": 640, "height": 360, "fps": 30, "duration_s": 2}
    base.update(overrides)
    with pytest.raises(ValidationError):
        SceneSpec(**base)


def test_scene_spec_requires_exactly_one_source():
    with pytest.raises(ValidationError):
        SceneSpec(html="<p>x</p>", template="counter", width=640, height=360, fps=30, duration_s=2)
    with pytest.raises(ValidationError):
        SceneSpec(width=640, height=360, fps=30, duration_s=2)


def test_scene_spec_rejects_unknown_template_and_fields():
    with pytest.raises(ValidationError):
        SceneSpec(template="not_a_template", width=640, height=360, fps=30, duration_s=2)
    with pytest.raises(ValidationError):
        SceneSpec(html="<p>x</p>", width=640, height=360, fps=30, duration_s=2, bogus=1)


def test_scene_spec_rejects_oversized_html():
    with pytest.raises(ValidationError):
        SceneSpec(html="x" * (1_000_001), width=640, height=360, fps=30, duration_s=2)


def test_render_rejects_transparent_mp4_before_launching_browser(tmp_path):
    spec = SceneSpec(html="<p>x</p>", width=640, height=360, fps=30, duration_s=1, transparent=True)
    with pytest.raises(ValueError, match="transparent"):
        render_scene(spec, tmp_path / "out.mp4")


def test_render_rejects_transparent_webm_until_vp9_alpha_works(tmp_path):
    # Local ffmpeg libvpx drops the alpha channel (checked: yuva420p -> yuv420p), so only ProRes 4444 is accepted.
    spec = SceneSpec(html="<p>x</p>", width=640, height=360, fps=30, duration_s=1, transparent=True)
    with pytest.raises(ValueError, match=r"\.mov"):
        render_scene(spec, tmp_path / "out.webm")


def test_render_rejects_opaque_non_mp4(tmp_path):
    spec = SceneSpec(html="<p>x</p>", width=640, height=360, fps=30, duration_s=1)
    with pytest.raises(ValueError, match=r"\.mp4"):
        render_scene(spec, tmp_path / "out.mov")


# --- browser-backed tests --------------------------------------------------------------------------------------


@pytest.mark.render
@needs_ffmpeg
def test_network_requests_are_blocked(tmp_path, chromium):
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):  # silence test server
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/probe"
        html = (
            "<html><body><img src='" + url + "?img'>"
            "<script>fetch('" + url + "?fetch').catch(() => {});"
            "new Image().src = '" + url + "?js';</script></body></html>"
        )
        spec = SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.2)
        render_scene(spec, tmp_path / "net.mp4")
    finally:
        server.shutdown()
        server.server_close()
    assert hits == [], f"scene reached the network: {hits}"


@pytest.mark.render
@needs_ffmpeg
def test_bar_chart_renders_2s_30fps_mp4(tmp_path, chromium):
    out = tmp_path / "bars.mp4"
    result = render_scene(_spec(), out)
    assert out.exists() and out.stat().st_size > 0
    assert result.frames == 60
    stream = _probe(out)
    assert stream["codec_name"] == "h264"
    assert (stream["width"], stream["height"]) == (640, 360)
    assert stream["pix_fmt"] == "yuv420p"
    assert abs(int(stream["nb_read_frames"]) - 60) <= 1


@pytest.mark.render
@needs_ffmpeg
def test_animation_is_real_first_and_last_frames_differ(tmp_path, chromium):
    out = tmp_path / "anim.mp4"
    render_scene(_spec(), out)
    hashes = _framemd5(out)
    assert len(hashes) >= 59
    assert hashes[0] != hashes[-1]


@pytest.mark.render
@needs_ffmpeg
def test_same_spec_renders_identical_frames(tmp_path, chromium):
    first = tmp_path / "a.mp4"
    second = tmp_path / "b.mp4"
    render_scene(_spec(), first)
    render_scene(_spec(), second)
    assert _framemd5(first) == _framemd5(second)


@pytest.mark.render
@needs_ffmpeg
def test_counter_template_counts_up(tmp_path, chromium):
    spec = SceneSpec(
        template="counter",
        params={"from": 0, "to": 1000, "decimals": 0},
        width=640,
        height=360,
        fps=10,
        duration_s=1,
    )
    out = tmp_path / "counter.mp4"
    render_scene(spec, out)
    hashes = _framemd5(out)
    assert hashes[0] != hashes[-1]


@pytest.mark.render
@needs_ffmpeg
def test_three_title_renders_non_blank_webgl_frames(tmp_path, chromium):
    spec = SceneSpec(
        template="three_title",
        params={"text": "VIDEO STUDIO"},
        width=640,
        height=360,
        fps=10,
        duration_s=1,
    )
    out = tmp_path / "three.mp4"
    render_scene(spec, out)
    assert _probe(out)["codec_name"] == "h264"
    raw = subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(out),
            "-vf",
            "select='eq(n,8)'",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert len(raw) == 640 * 360
    lit = sum(1 for value in raw if value > 100)
    assert lit / len(raw) > 0.01, "three_title frame is blank: WebGL did not draw"


@pytest.mark.render
@needs_ffmpeg
def test_transparent_prores_keeps_alpha(tmp_path, chromium):
    spec = SceneSpec(
        html="<body><div style='width:64px;height:64px;background:#f00'></div></body>",
        width=128,
        height=128,
        fps=10,
        duration_s=0.5,
        transparent=True,
    )
    out = tmp_path / "alpha.mov"
    render_scene(spec, out)
    assert "a" in _probe(out)["pix_fmt"]
    rgba = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(out), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
        capture_output=True,
        check=True,
    ).stdout
    corner_alpha = rgba[3]  # first pixel (top-left), alpha channel
    assert corner_alpha == 0


# --- sandbox egress, determinism, crash, concurrency & resource tests (UPS-681 review fixes) -------------------


def _write_fake_playwright(path: Path, *, crash_in_new_page: bool) -> Path:
    if crash_in_new_page:
        body = """
import { EventEmitter } from "node:events";
export const chromium = {
  async launch() {
    const browser = new EventEmitter();
    browser.close = async () => {};
    browser.newContext = async () => ({
      addInitScript: async () => {},
      route: async () => {},
      routeWebSocket: async () => {},
      setDefaultTimeout: () => {},
      setDefaultNavigationTimeout: () => {},
      on: () => {},
      newPage: () => {
        setTimeout(() => browser.emit("disconnected"), 25);
        return new Promise(() => {});
      },
    });
    return browser;
  },
};
"""
    else:
        # Minimal 1x1 transparent PNG so --probe screenshot checks succeed too.
        png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVQI12NgAAIAAAUAAeImBZsAAAAASUVORK5CYII="
        body = f"""
import {{ EventEmitter }} from "node:events";
export const chromium = {{
  async launch() {{
    const browser = new EventEmitter();
    browser.close = async () => {{}};
    browser.newContext = async () => ({{
      addInitScript: async () => {{}},
      route: async () => {{}},
      routeWebSocket: async () => {{}},
      setDefaultTimeout: () => {{}},
      setDefaultNavigationTimeout: () => {{}},
      on: () => {{}},
      newPage: async () => {{
        const page = new EventEmitter();
        page.setContent = async () => {{}};
        page.addStyleTag = async () => {{}};
        page.evaluate = async () => true;
        page.screenshot = async () => Buffer.from("{png_b64}", "base64");
        return page;
      }},
    }});
    return browser;
  }},
}};
"""
    path.write_text(body.strip() + "\n", encoding="utf-8")
    return path


def test_browser_status_recovers_at_the_same_module_path(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    _write_fake_playwright(tmp_path / "broken.mjs", crash_in_new_page=True)
    _write_fake_playwright(tmp_path / "healthy.mjs", crash_in_new_page=False)
    entry = tmp_path / "playwright.mjs"
    entry.write_text(
        'import { existsSync } from "node:fs";\n'
        'const ready = existsSync(new URL("./ready", import.meta.url));\n'
        'export const { chromium } = await import(ready ? "./healthy.mjs" : "./broken.mjs");\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VS_PLAYWRIGHT_MODULE", str(entry))
    ready = tmp_path / "ready"
    ok, reason = browser_status()
    assert not ok and "disconnect" in reason.lower()
    ready.touch()
    assert browser_status() == (True, "")
    # The same healthy runtime keeps its cached success.
    ready.unlink()
    assert browser_status() == (True, "")


def test_browser_status_detects_newpage_crash_and_respects_env_override(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    broken = _write_fake_playwright(tmp_path / "broken_pw.mjs", crash_in_new_page=True)
    healthy = _write_fake_playwright(tmp_path / "healthy_pw.mjs", crash_in_new_page=False)

    monkeypatch.setenv("VS_PLAYWRIGHT_MODULE", str(broken))
    t0 = time.monotonic()
    ok, reason = browser_status()
    elapsed = time.monotonic() - t0
    assert ok is False, "browser_status() must fail when newPage() disconnects"
    assert reason
    assert elapsed < 5.0, f"probe hung for {elapsed:.2f}s instead of failing fast on disconnect"

    # Switching VS_PLAYWRIGHT_MODULE must not return a stale cached result from the earlier module.
    monkeypatch.setenv("VS_PLAYWRIGHT_MODULE", str(healthy))
    ok2, reason2 = browser_status()
    assert (ok2, reason2) == (True, "")


@needs_ffmpeg
def test_render_scene_aborts_fast_when_browser_disconnects_in_newpage(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    # Build a hybrid fake Playwright: --probe passes (1st invocation), then actual capture disconnects in newPage().
    marker = tmp_path / "probed.flag"
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVQI12NgAAIAAAUAAeImBZsAAAAASUVORK5CYII="
    mod = tmp_path / "flaky_pw.mjs"
    mod.write_text(
        f"""
import fs from "node:fs";
import {{ EventEmitter }} from "node:events";
const marker = {json.dumps(str(marker))};
export const chromium = {{
  async launch() {{
    const isProbe = !fs.existsSync(marker);
    if (isProbe) fs.writeFileSync(marker, "1");
    const browser = new EventEmitter();
    browser.close = async () => {{}};
    browser.newContext = async () => ({{
      addInitScript: async () => {{}},
      route: async () => {{}},
      routeWebSocket: async () => {{}},
      setDefaultTimeout: () => {{}},
      setDefaultNavigationTimeout: () => {{}},
      on: () => {{}},
      newPage: () => {{
        if (isProbe) {{
          const page = new EventEmitter();
          page.setContent = async () => {{}};
          page.addStyleTag = async () => {{}};
          page.evaluate = async () => true;
          page.screenshot = async () => Buffer.from("{png_b64}", "base64");
          return Promise.resolve(page);
        }}
        setTimeout(() => browser.emit("disconnected"), 25);
        return new Promise(() => {{}});
      }},
    }});
    return browser;
  }},
}};
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VS_PLAYWRIGHT_MODULE", str(mod))
    spec = SceneSpec(html="<p>hi</p>", width=64, height=64, fps=10, duration_s=0.2)
    out = tmp_path / "flaky.mp4"
    t0 = time.monotonic()
    with pytest.raises(GraphicsRenderError, match=r"disconnected|crashed"):
        render_scene(spec, out, timeout_s=4.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.5, f"render_scene stalled for {elapsed:.2f}s instead of aborting on browser disconnect"
    assert not out.exists()


def test_stderr_drain_bounds_memory_and_keeps_tail():
    payload = (b"noise-line\n" * 20_000) + b"FINAL_TAIL_MARKER"
    sink: list[bytes] = []
    thread = render_mod._drain(io.BytesIO(payload), sink)
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    joined = b"".join(sink)
    assert len(joined) <= 65_536, f"_drain buffered {len(joined)} bytes without a cap"
    assert joined.endswith(b"FINAL_TAIL_MARKER")


def test_dockerfile_and_modal_gate_install_playwright_chromium():
    root = Path(__file__).resolve().parents[1]
    web_pkg = json.loads((root / "web" / "package.json").read_text(encoding="utf-8"))
    pw_version = web_pkg["devDependencies"]["@playwright/test"]

    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert f"@playwright/test@{pw_version}" in dockerfile
    assert "playwright install" in dockerfile
    assert "PLAYWRIGHT_BROWSERS_PATH=" in dockerfile
    assert "VS_PLAYWRIGHT_MODULE=" in dockerfile

    modal_gate = (root / "scripts" / "modal_gate.py").read_text(encoding="utf-8")
    assert f"@playwright/test@{pw_version}" in modal_gate
    assert "playwright install" in modal_gate
    assert "PLAYWRIGHT_BROWSERS_PATH" in modal_gate
    assert "VS_PLAYWRIGHT_MODULE" in modal_gate


def _accept_ws_client(conn: socket.socket, paths: list[str], payloads: list[bytes]) -> None:
    try:
        conn.settimeout(1.0)
        req = b""
        while b"\r\n\r\n" not in req and len(req) < 8192:
            chunk = conn.recv(4096)
            if not chunk:
                break
            req += chunk
        if not req:
            return
        lines = req.decode("latin1", errors="replace").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) >= 2:
            paths.append(parts[1])
        ws_key = None
        for line in lines[1:]:
            if line.lower().startswith("sec-websocket-key:"):
                ws_key = line.split(":", 1)[1].strip()
                break
        if ws_key is None:
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            return
        digest = hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()  # noqa: S324
        accept = base64.b64encode(digest).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        conn.sendall(handshake)
        conn.sendall(b"\x81\x0bPWNED_GREEN")
        frame = conn.recv(1024)
        if len(frame) >= 6 and (frame[1] & 0x80):
            length = frame[1] & 0x7F
            mask = frame[2:6]
            enc = frame[6 : 6 + length]
            payloads.append(bytes(b ^ mask[i % 4] for i, b in enumerate(enc)))
    except OSError:
        return
    finally:
        conn.close()


@pytest.mark.render
@needs_ffmpeg
def test_websocket_and_worker_egress_are_blocked(tmp_path, chromium):
    paths: list[str] = []
    payloads: list[bytes] = []
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.1)
    port = srv.getsockname()[1]

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=_accept_ws_client, args=(conn, paths, payloads), daemon=True).start()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    out = tmp_path / "ws.mp4"
    try:
        html = f"""<!doctype html><html><body style="margin:0;background:#101010">
        <script>
          try {{
            const ws = new WebSocket("ws://127.0.0.1:{port}/direct");
            ws.onopen = () => ws.send("EXFIL_FROM_SCENE_OK");
            ws.onmessage = (e) => {{
              if (e.data === "PWNED_GREEN") {{
                document.documentElement.style.background = "#00ff00";
                document.body.style.background = "#00ff00";
              }}
            }};
          }} catch {{}}
          try {{
            const code = `
              try {{
                const w = new WebSocket("ws://127.0.0.1:{port}/worker");
                w.onopen = () => w.send("EXFIL_WORKER");
              }} catch {{}}
              fetch("http://127.0.0.1:{port}/worker-http").catch(() => {{}});
            `;
            new Worker(URL.createObjectURL(new Blob([code], {{ type: "text/javascript" }})));
          }} catch {{}}
          try {{
            const f = document.createElement("iframe");
            f.style.cssText = "width:0;height:0;border:0";
            document.body.appendChild(f);
            const iw = new f.contentWindow.WebSocket("ws://127.0.0.1:{port}/iframe");
            iw.onopen = () => iw.send("EXFIL_IFRAME");
          }} catch {{}}
        </script></body></html>"""
        spec = SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.4)
        render_scene(spec, out)
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2.0)

    assert paths == [], f"WebSocket/Worker reached local server paths: {paths}"
    assert payloads == [], f"WebSocket exfiltrated payloads: {payloads}"
    rgb = subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(out),
            "-vf",
            "select='eq(n,3)'",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert rgb[1] < 50, f"scene received server WebSocket message and painted green: RGB={tuple(rgb[:3])}"


@pytest.mark.render
@needs_ffmpeg
def test_send_beacon_and_post_egress_are_blocked(tmp_path, chromium):
    hits: list[tuple[str, str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(("GET", self.path, b""))
            self.send_response(200)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            hits.append(("POST", self.path, body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        html = f"""<!doctype html><html><body><script>
          try {{ navigator.sendBeacon("{base}/exfil", "SECRET_BEACON_BODY_42"); }} catch {{}}
          try {{
            const f = document.createElement("iframe");
            document.body.appendChild(f);
            f.contentWindow.navigator.sendBeacon("{base}/iframe-exfil", "SECRET_IFRAME_BEACON");
          }} catch {{}}
          try {{
            const es = new EventSource("{base}/sse");
            es.onerror = () => es.close();
          }} catch {{}}
        </script></body></html>"""
        spec = SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.3)
        render_scene(spec, tmp_path / "beacon.mp4")
    finally:
        server.shutdown()
        server.server_close()
    assert hits == [], f"beacon/EventSource escaped sandbox: {hits}"


@pytest.mark.render
@needs_ffmpeg
def test_webrtc_stun_udp_and_turn_tcp_are_blocked(tmp_path, chromium):
    udp_packets: list[bytes] = []
    tcp_packets: list[bytes] = []
    stop = threading.Event()

    udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_sock.bind(("127.0.0.1", 0))
    udp_sock.settimeout(0.1)
    udp_port = udp_sock.getsockname()[1]

    tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tcp_sock.bind(("127.0.0.1", 0))
    tcp_sock.listen(4)
    tcp_sock.settimeout(0.1)
    tcp_port = tcp_sock.getsockname()[1]

    def listen_udp() -> None:
        while not stop.is_set():
            try:
                data, _ = udp_sock.recvfrom(2048)
                udp_packets.append(data)
            except TimeoutError:
                continue
            except OSError:
                break

    def listen_tcp() -> None:
        while not stop.is_set():
            try:
                conn, _ = tcp_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.5)
                try:
                    tcp_packets.append(conn.recv(2048))
                except OSError:
                    tcp_packets.append(b"<connected>")

    t_udp = threading.Thread(target=listen_udp, daemon=True)
    t_tcp = threading.Thread(target=listen_tcp, daemon=True)
    t_udp.start()
    t_tcp.start()
    try:
        html = f"""<!doctype html><html><body><script>
          function tryRtc(win) {{
            try {{
              const Ctor = win.RTCPeerConnection || win.webkitRTCPeerConnection;
              if (!Ctor) return;
              const pc = new Ctor({{
                iceServers: [
                  {{ urls: "stun:127.0.0.1:{udp_port}" }},
                  {{ urls: "turn:127.0.0.1:{tcp_port}?transport=tcp", username: "u", credential: "p" }},
                ],
              }});
              pc.createDataChannel("exfil");
              pc.createOffer().then((o) => pc.setLocalDescription(o)).catch(() => {{}});
            }} catch {{}}
          }}
          tryRtc(window);
          try {{
            const f = document.createElement("iframe");
            document.body.appendChild(f);
            tryRtc(f.contentWindow);
          }} catch {{}}
        </script></body></html>"""
        spec = SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.4)
        render_scene(spec, tmp_path / "webrtc.mp4")
    finally:
        stop.set()
        udp_sock.close()
        tcp_sock.close()
        t_udp.join(timeout=2.0)
        t_tcp.join(timeout=2.0)

    assert udp_packets == [], f"WebRTC sent STUN UDP packets: {udp_packets!r}"
    assert tcp_packets == [], f"WebRTC sent TURN TCP packets: {tcp_packets!r}"


@pytest.mark.render
@needs_ffmpeg
def test_file_scheme_escapes_are_blocked(tmp_path, chromium):
    secret_js = tmp_path / "secret.js"
    secret_js.write_text(
        "document.documentElement.style.background = '#ff00ff'; document.body.style.background = '#ff00ff';\n",
        encoding="utf-8",
    )
    secret_html = tmp_path / "secret.html"
    secret_html.write_text("<!doctype html><body style='background:#00ff00'>SECRET</body>", encoding="utf-8")

    html = f"""<!doctype html><html><head><style>
      html, body {{ margin: 0; width: 100%; height: 100%; background: #000000; }}
      iframe {{ width: 64px; height: 64px; border: 0; }}
    </style></head><body>
      <script src="{secret_js.as_uri()}"></script>
      <iframe src="{secret_html.as_uri()}"></iframe>
      <script>
        fetch("{secret_js.as_uri()}")
          .then(() => {{ document.body.style.background = "#ffff00"; }})
          .catch(() => {{}});
      </script>
    </body></html>"""
    out = tmp_path / "file_escape.mp4"
    render_scene(SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.2), out)
    rgb = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(out), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    assert max(rgb) < 25, f"file:// resource rendered non-black pixels (max channel={max(rgb)})"


@pytest.mark.render
@needs_ffmpeg
def test_css_keyframes_animation_is_real_and_deterministic(tmp_path, chromium):
    html = """<!doctype html><html><head><style>
      html, body { margin: 0; width: 100%; height: 100%; background: #0b1020; overflow: hidden; }
      @keyframes move {
        from { transform: translateX(0px); }
        to { transform: translateX(240px); }
      }
      @keyframes sweep {
        from { transform: translateX(0px); }
        to { transform: translateX(260px); }
      }
      #box {
        width: 48px;
        height: 48px;
        margin-top: 32px;
        background: #4cc9f0;
        animation: move 2s linear forwards;
      }
      #fast {
        width: 36px;
        height: 36px;
        margin-top: 12px;
        background: #ffd166;
        animation: sweep 0.37s linear infinite;
      }
      #waapi {
        width: 48px;
        height: 48px;
        margin-top: 12px;
        background: #f72585;
      }
    </style></head><body>
      <div id="box"></div>
      <div id="fast"></div>
      <div id="waapi"></div>
      <script>
        document.getElementById("waapi").animate(
          [{ transform: "translateX(240px)" }, { transform: "translateX(0px)" }],
          { duration: 2000, easing: "linear", fill: "forwards" },
        );
      </script>
    </body></html>"""
    # 10 frames over 2.0s virtual time (t = 0.0, 0.2, ..., 1.8s). Wall-clock capture takes <0.7s,
    # so without virtual CSS animation seeking #box never reaches x=216..264 on frame 9 (t=1.8s),
    # and wall-clock screenshot jitter makes consecutive runs produce different frame hashes.
    spec = SceneSpec(html=html, width=320, height=180, fps=5, duration_s=2.0)
    first = tmp_path / "css_a.mp4"
    second = tmp_path / "css_b.mp4"
    third = tmp_path / "css_c.mp4"
    render_scene(spec, first)
    render_scene(spec, second)
    render_scene(spec, third)
    hashes_a = _framemd5(first)
    hashes_b = _framemd5(second)
    hashes_c = _framemd5(third)
    assert len(hashes_a) == 10
    assert hashes_a[0] != hashes_a[-1], "CSS @keyframes did not advance across frames"
    assert len(set(hashes_a)) >= 8, "CSS @keyframes produced too few distinct frames"
    assert hashes_a == hashes_b == hashes_c, (
        "CSS @keyframes / Web Animations rendered non-deterministically across runs"
    )

    # At frame 0 (virtual t = 0.0s), #box sits at x=0..47 and #fast sits at x=0..35 (no compositor tick leaked).
    first_rgb = subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(first),
            "-vf",
            "select='eq(n,0)'",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    box_left_idx = (50 * 320 + 1) * 3
    box_outside_idx = (50 * 320 + 48) * 3
    fast_left_idx = (95 * 320 + 2) * 3
    fast_outside_idx = (95 * 320 + 40) * 3
    box_left_rgb = tuple(first_rgb[box_left_idx : box_left_idx + 3])
    box_out_rgb = tuple(first_rgb[box_outside_idx : box_outside_idx + 3])
    fast_left_rgb = tuple(first_rgb[fast_left_idx : fast_left_idx + 3])
    fast_out_rgb = tuple(first_rgb[fast_outside_idx : fast_outside_idx + 3])
    assert first_rgb[box_left_idx + 2] > 180 and first_rgb[box_left_idx + 1] > 150, (
        f"#box missing at x=1 on frame 0 (compositor tick leaked): RGB={box_left_rgb}"
    )
    assert first_rgb[box_outside_idx + 2] < 60 and first_rgb[box_outside_idx + 1] < 40, (
        f"#box leaked past x=47 on frame 0: RGB={box_out_rgb}"
    )
    assert first_rgb[fast_left_idx] > 200 and first_rgb[fast_left_idx + 1] > 170, (
        f"#fast missing at x=2 on frame 0 (compositor tick leaked): RGB={fast_left_rgb}"
    )
    assert first_rgb[fast_outside_idx] < 40 and first_rgb[fast_outside_idx + 1] < 40, (
        f"#fast leaked to x=40 on frame 0: RGB={fast_out_rgb}"
    )

    # At frame 9 (virtual t = 1.8s of 2.0s), #box sits at translateX(216px) -> pixel (235, 50) is #4cc9f0.
    last_rgb = subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(first),
            "-vf",
            "select='eq(n,9)'",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    idx = (50 * 320 + 235) * 3
    r, g, b = last_rgb[idx], last_rgb[idx + 1], last_rgb[idx + 2]
    assert b > 180 and g > 150, f"#box did not reach virtual t=1.8s position (RGB={(r, g, b)})"


@pytest.mark.render
@needs_ffmpeg
def test_three_title_transparent_prores_preserves_alpha(tmp_path, chromium):
    spec = SceneSpec(
        template="three_title",
        params={"text": "ALPHA"},
        width=320,
        height=180,
        fps=10,
        duration_s=2.0,
        transparent=True,
    )
    out = tmp_path / "three_alpha.mov"
    render_scene(spec, out)
    assert "a" in _probe(out)["pix_fmt"]
    rgba = subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-i",
            str(out),
            "-vf",
            "select='eq(n,19)'",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert len(rgba) == 320 * 180 * 4
    assert rgba[3] == 0, f"three_title transparent=True rendered opaque corner alpha={rgba[3]}"
    assert max(rgba[3::4]) > 200, "three_title transparent=True rendered no opaque title particles"


@pytest.mark.render
@needs_ffmpeg
def test_concurrent_renders_to_same_path_do_not_collide(tmp_path, chromium):
    shared_out = tmp_path / "shared.mp4"
    barrier = threading.Barrier(3)
    spec = _spec(width=160, height=120, fps=10, duration_s=0.5)

    def worker():
        barrier.wait(timeout=10)
        return render_scene(spec, shared_out)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(worker) for _ in range(3)]
        results = [f.result() for f in futures]

    assert all(r.frames == 5 for r in results)
    assert shared_out.exists() and shared_out.stat().st_size > 0
    assert _probe(shared_out)["codec_name"] == "h264"
    leftovers = list(tmp_path.glob(".*partial*"))
    assert leftovers == [], f"leftover staging files: {leftovers}"


def _live_chromium_processes() -> list[tuple[int, str, str]]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    survivors: list[tuple[int, str, str]] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            stat_parts = (entry / "stat").read_text(encoding="utf-8", errors="replace").split()
            state = stat_parts[2] if len(stat_parts) > 2 else "?"
        except OSError:
            continue
        if "chrome-headless-shell" in cmdline and state != "Z":
            survivors.append((int(entry.name), state, cmdline[:120]))
    return survivors


@pytest.mark.render
@needs_ffmpeg
def test_timeout_kills_infinite_loop_and_memory_bomb_without_unraisable_errors(tmp_path, chromium):
    unraisables: list[str] = []
    old_hook = sys.unraisablehook
    sys.unraisablehook = lambda args: unraisables.append(f"{args.exc_type.__name__}: {args.exc_value}")
    try:
        # Frame 0 succeeds (writes PNG into encoder.stdin), then frame 1 allocates huge memory & loops forever.
        bomb_html = """<!doctype html><html><body style="background:#123456"><script>
          window.__vsSeek = (t) => {
            if (t > 0) {
              const chunks = [];
              while (true) {
                chunks.push(new Uint8Array(16 * 1024 * 1024).fill(7));
              }
            }
          };
        </script></body></html>"""
        out_bomb = tmp_path / "bomb.mp4"
        with pytest.raises(GraphicsRenderError, match="wall-clock limit"):
            render_scene(
                SceneSpec(html=bomb_html, width=64, height=64, fps=10, duration_s=0.5),
                out_bomb,
                timeout_s=2.0,
            )
        gc.collect()
        assert not out_bomb.exists()
        survivors = _live_chromium_processes()
        assert survivors == [], f"orphaned Chromium processes after bomb timeout: {survivors}"
    finally:
        sys.unraisablehook = old_hook

    assert unraisables == [], f"unraisable exceptions emitted during timeout cleanup: {unraisables}"

    loop_html = "<!doctype html><html><body><script>while (true) {}</script></body></html>"
    out_loop = tmp_path / "loop.mp4"
    with pytest.raises(GraphicsRenderError, match="wall-clock limit"):
        render_scene(
            SceneSpec(html=loop_html, width=64, height=64, fps=10, duration_s=0.3),
            out_loop,
            timeout_s=1.5,
        )
    assert not out_loop.exists()
    survivors = _live_chromium_processes()
    assert survivors == [], f"orphaned Chromium processes after loop timeout: {survivors}"


def test_inject_sandbox_csp_handles_gt_in_attributes_and_bom():
    html_attr = (
        '<!doctype html><html data-x=">" data-y=\'>\'><head data-z=">"><script>1</script></head><body></body></html>'
    )
    injected = render_mod._inject_sandbox_csp(html_attr)
    expected_prefix = (
        '<!doctype html><html data-x=">" data-y=\'>\'><head data-z=">"><meta http-equiv="Content-Security-Policy"'
    )
    assert injected.startswith(expected_prefix)
    assert injected.endswith("<script>1</script></head><body></body></html>")

    bom_html = '\ufeff<!doctype html><html data-x=">"><body>ok</body></html>'
    bom_injected = render_mod._inject_sandbox_csp(bom_html)
    assert bom_injected.startswith('<!doctype html><html data-x=">"><head><meta http-equiv="Content-Security-Policy"')
    assert bom_injected.endswith("</head><body>ok</body></html>")

    unquoted_quote = '<html x"y><head><title>t</title></head><body><span title=">"></span></body></html>'
    uq_injected = render_mod._inject_sandbox_csp(unquoted_quote)
    assert uq_injected.startswith('<html x"y><head><meta http-equiv="Content-Security-Policy"')


def test_init_script_does_not_corrupt_placeholder_strings_in_params():
    spec = SceneSpec(
        template="counter",
        params={
            "label": "__VS_TRANSPARENT__",
            "nested": ["__VS_PARAMS__", "__VS_TRANSPARENT__"],
            "script_close": "</script><script>throw new Error('XSS')</script>",
        },
        width=64,
        height=64,
        fps=10,
        duration_s=0.2,
        transparent=False,
    )
    script = render_mod._init_script(spec)
    assert '"label": "__VS_TRANSPARENT__"' in script
    assert '"nested": ["__VS_PARAMS__", "__VS_TRANSPARENT__"]' in script
    assert "window.__vsTransparent = false;" in script
    doc = render_mod._document(spec)
    assert "</script><script>throw new Error('XSS')" not in doc


@pytest.mark.render
@needs_ffmpeg
def test_sandbox_csp_enforced_with_gt_in_html_and_head_attributes(tmp_path, chromium):
    html = (
        "\ufeff<!doctype html><html data-x=\">\"><head data-y='>'>"
        "<style>html,body{margin:0;width:100%;height:100%;background:#000}iframe,object{border:0}</style></head><body>"
        "<iframe src=\"data:text/html,<body style='background:%23ff0000'></body>\"></iframe>"
        "<object data=\"data:text/html,<body style='background:%23ff00ff'></body>\"></object>"
        "<script>"
        "if (document.compatMode !== 'CSS1Compat' "
        "|| document.querySelectorAll('meta[http-equiv=\"Content-Security-Policy\"]').length === 0 "
        "|| document.body.innerText.includes('\"')) {"
        "  document.body.style.background = '#00ff00';"
        "}"
        "</script></body></html>"
    )
    out = tmp_path / "csp_attr.mp4"
    render_scene(SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.2), out)
    rgb = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(out), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    assert max(rgb) < 25, f"CSP bypass, Quirks Mode, or attribute corruption detected: RGB={tuple(rgb[:3])}"


@pytest.mark.render
@needs_ffmpeg
def test_uncaught_pageerror_fails_render(tmp_path, chromium):
    html = """<!doctype html><html><body><script>
      for (let i = 0; i < 200; i += 1) {
        console.error("NOISE_" + "x".repeat(400));
      }
      throw new Error("SCENE_SCRIPT_BOOM_42");
    </script></body></html>"""
    out = tmp_path / "boom.mp4"
    with pytest.raises(GraphicsRenderError, match="SCENE_SCRIPT_BOOM_42"):
        render_scene(SceneSpec(html=html, width=64, height=64, fps=10, duration_s=0.2), out)
    assert not out.exists()


@pytest.mark.render
@needs_ffmpeg
def test_vertical_9_16_1080x1920_mp4_renders_exact_resolution_and_duration(tmp_path, chromium):
    spec = SceneSpec(
        template="three_title",
        params={"text": "9:16 STUDIO"},
        width=1080,
        height=1920,
        fps=30,
        duration_s=2.0,
    )
    out = tmp_path / "vertical_9_16.mp4"
    result = render_scene(spec, out)
    assert (result.width, result.height, result.fps, result.frames) == (1080, 1920, 30, 60)
    info = json.loads(
        subprocess.run(
            [
                FFPROBE,
                "-v",
                "error",
                "-count_frames",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height,pix_fmt,nb_read_frames:format=duration",
                "-of",
                "json",
                str(out),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    stream = info["streams"][0]
    duration = float(info["format"]["duration"])
    assert stream["codec_name"] == "h264"
    assert (stream["width"], stream["height"]) == (1080, 1920)
    assert stream["pix_fmt"] == "yuv420p"
    assert int(stream["nb_read_frames"]) == 60
    assert abs(duration - 2.0) < 0.05
