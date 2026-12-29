"""Still capture through the graphics renderer's Chromium sandbox."""

import base64
import io
import json
import os
import shutil
import signal
import subprocess
import time
import zlib
from pathlib import Path

import pytest
from PIL import Image

from video_studio.graphics import render as graphics
from video_studio.illustrate.build import compose_scene
from video_studio.illustrate.provider import SvgKitMediaProvider
from video_studio.illustrate.raster import rasterize_svg
from video_studio.providers.base import ProviderError

FIXTURES = Path(__file__).parent / "fixtures" / "illustrate"


@pytest.mark.parametrize("override", [False, True])
def test_raster_propagates_validated_operator_browser(tmp_path, monkeypatch, override):
    entry = tmp_path / "playwright.mjs"
    entry.write_text("// fixture")
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    if override:
        executable = tmp_path / "browser"
        executable.write_text("fixture")
        executable.chmod(0o700)
        alias = tmp_path / "browser-link"
        alias.symlink_to(executable)
        monkeypatch.setenv(graphics.CHROMIUM_ENV, str(alias))
    else:
        executable = None
        monkeypatch.delenv(graphics.CHROMIUM_ENV, raising=False)

    def capture(_node, config, _home, _deadline, _timeout):
        cfg = json.loads(config.read_text())
        assert cfg["chromiumExecutable"] == (str(executable.resolve()) if executable else None)
        Image.new("RGB", (64, 64), "green").save(cfg["still"]["path"])

    monkeypatch.setattr("video_studio.illustrate.raster._capture_still", capture)
    out = tmp_path / "result.png"
    assert rasterize_svg(compose_scene("<g/>", canvas=(64, 64)), out, width=64, height=64) == out
    assert out.is_file()


def test_undecodable_svg_screenshot_preserves_previous_png(tmp_path, monkeypatch):
    entry = tmp_path / "playwright.mjs"
    entry.touch()
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    out = tmp_path / "scene.png"
    Image.new("RGB", (64, 64), "green").save(out)
    previous = out.read_bytes()
    # Keep PNG structure and chunk CRCs valid but make IDAT undecodable.
    damaged = bytearray(previous)
    chunk = damaged.index(b"IDAT")
    end = chunk + 4 + int.from_bytes(damaged[chunk - 4 : chunk], "big")
    damaged[chunk + 4] = 0
    damaged[end : end + 4] = zlib.crc32(damaged[chunk:end]).to_bytes(4, "big")
    with Image.open(io.BytesIO(damaged)) as image:
        image.verify()

    def capture(_node, config, _home, _deadline, _timeout):
        Path(json.loads(config.read_text())["still"]["path"]).write_bytes(damaged)

    monkeypatch.setattr("video_studio.illustrate.raster._capture_still", capture)
    with pytest.raises(graphics.GraphicsRenderError, match="invalid SVG screenshot"):
        rasterize_svg(compose_scene("<g/>", canvas=(64, 64)), out, width=64, height=64)
    assert out.read_bytes() == previous
    assert sorted(p.name for p in tmp_path.iterdir()) == ["playwright.mjs", "scene.png"]


def test_invalid_operator_browser_refused_before_raster_spawn(tmp_path, monkeypatch):
    entry = tmp_path / "playwright.mjs"
    entry.write_text("// fixture")
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    monkeypatch.setenv(graphics.CHROMIUM_ENV, "relative/browser")

    def unexpected(*args, **kwargs):
        pytest.fail("invalid operator executable reached capture")

    monkeypatch.setattr("video_studio.illustrate.raster._capture_still", unexpected)
    out = tmp_path / "result.png"
    out.write_bytes(b"previous artifact")
    with pytest.raises(ValueError, match="VS_CHROMIUM_EXECUTABLE"):
        rasterize_svg(compose_scene("<g/>", canvas=(64, 64)), out, width=64, height=64)
    assert out.read_bytes() == b"previous artifact"


@pytest.mark.render
@pytest.mark.parametrize("filename", ["s004.svgfrag", "s008.svgfrag", "s011.svgfrag"])
@pytest.mark.parametrize("canvas", [(1920, 1080), (1080, 1920)])
def test_rasterizes_each_scene_at_both_sizes(tmp_path, chromium, filename, canvas):
    svg = compose_scene((FIXTURES / filename).read_text(encoding="utf-8"), canvas=canvas)
    # Checks the image, not speed: Chromium startup alone can pass the 30s product default on a loaded machine.
    out = rasterize_svg(svg, tmp_path / "scene.png", width=canvas[0], height=canvas[1], timeout_s=180)
    with Image.open(out) as image:
        assert image.format == "PNG"
        assert image.size == canvas
        assert len(image.convert("RGB").resize((64, 64)).getcolors(4096)) > 10


def test_still_mode_applies_shared_sandbox_and_caps_png(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node is not on PATH")
    source = tmp_path / "sample.png"
    Image.new("RGB", (64, 64), "green").save(source)
    entry = tmp_path / "playwright.mjs"
    entry.write_text(
        """
import assert from "node:assert/strict";
import fs from "node:fs";
export const chromium = {launch: async ({headless, args}) => {
  assert(headless);
  for (const flag of [
    "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=socks5://sandbox.invalid:1",
    "--proxy-bypass-list=<-loopback>", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--enforce-webrtc-ip-handling-policy", "--js-flags=--max-old-space-size=128",
  ]) assert(args.includes(flag), flag);
  return {on() {}, close: async () => {}, newContext: async (options) => {
    assert.equal(options.serviceWorkers, "block");
    assert.equal(options.acceptDownloads, false);
    let blockedRequest = false;
    let blockedWebSocket = false;
    return {on() {}, setDefaultTimeout() {}, setDefaultNavigationTimeout() {},
      route: async (pattern, handler) => {
        assert.equal(pattern, "**/*");
        const request = () => ({url: () => "https://example.invalid/picture.png"});
        await handler({request, abort: (reason) => {
          assert.equal(reason, "blockedbyclient");
          blockedRequest = true;
        }});
      },
      routeWebSocket: async (pattern, handler) => {
        assert.equal(pattern, "**/*");
        handler({close: ({code}) => {
          assert.equal(code, 1008);
          blockedWebSocket = true;
        }});
      },
      newPage: async () => ({on() {}, evaluate: async () => {},
        setContent: async (html) => {
          assert(blockedRequest && blockedWebSocket);
          assert(html.includes("connect-src 'none'"));
          assert(html.includes("worker-src 'none'"));
          assert(html.includes("default-src 'none'"));
          assert(html.indexOf("Content-Security-Policy") < html.indexOf("<svg"));
        },
        screenshot: async () => fs.readFileSync(SOURCE),
      }),
    };
  }};
}};
""".replace("SOURCE", json.dumps(str(source))),
        encoding="utf-8",
    )
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    svg = compose_scene("<g/>", canvas=(64, 64))
    out = tmp_path / "scene.png"
    assert rasterize_svg(svg, out, width=64, height=64).read_bytes() == source.read_bytes()
    with pytest.raises(graphics.GraphicsRenderError, match="PNG exceeds 16 byte limit"):
        rasterize_svg(svg, out, width=64, height=64, max_bytes=16)
    assert out.read_bytes() == source.read_bytes()  # failed capture keeps the published file
    assert list(tmp_path.glob(".doodle-*")) == []


@pytest.mark.render
def test_still_csp_blocks_svg_image_loads(tmp_path, chromium):
    small = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(small, format="PNG")
    data = base64.b64encode(small.getvalue()).decode("ascii")
    # Exercise the browser's independent resource policy by bypassing fragment sanitization here.
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
        f'<image width="64" height="64" href="data:image/png;base64,{data}"/></svg>'
    )
    out = rasterize_svg(svg, tmp_path / "blocked.png", width=64, height=64)
    # A blocked load leaves Chromium's broken-image placeholder, never the red test image.
    with Image.open(out) as image:
        rgb = image.convert("RGB")
        reds = [px for px in rgb.getdata() if px[0] > 200 and px[1] < 60 and px[2] < 60]
    assert reds == []

    # An external URL is blocked the same way (CSP + disabled DNS): identical output to the data: case.
    remote = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
        '<image width="64" height="64" href="https://example.com/red.png"/></svg>'
    )
    out_remote = rasterize_svg(remote, tmp_path / "blocked-remote.png", width=64, height=64)
    with Image.open(out) as a, Image.open(out_remote) as b:
        assert list(a.convert("RGB").getdata()) == list(b.convert("RGB").getdata())


def test_tiny_timeout_is_retryable(tmp_path, monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node is not on PATH")
    entry = tmp_path / "playwright.mjs"
    entry.write_text("setInterval(() => {}, 1000); await new Promise(() => {});", encoding="utf-8")
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    provider = SvgKitMediaProvider({"scene": '<circle cx="20" cy="20" r="10"/>'}, timeout_s=0.001)
    with pytest.raises(ProviderError, match="wall-clock limit") as error:
        provider.fetch("scene", 0, tmp_path, 64, 64)
    assert error.value.retryable
    assert list(tmp_path.rglob("*.png")) == []


@pytest.mark.render
def test_timeout_kills_launched_chromium(tmp_path, chromium, monkeypatch):
    pid_path = tmp_path / "browser-pid"
    entry = tmp_path / "stalled-playwright.mjs"
    actual_entry = graphics._playwright_entry().resolve().as_uri()
    entry.write_text(
        f"""
import {{chromium as real}} from {json.dumps(actual_entry)};
import fs from "node:fs";
export const chromium = {{launch: async (options) => {{
  const browser = await real.launch(options);
  const cdp = await browser.newBrowserCDPSession();
  const {{processInfo}} = await cdp.send("SystemInfo.getProcessInfo");
  fs.writeFileSync({json.dumps(str(pid_path))}, String(processInfo.find(p => p.type === "browser").id));
  await new Promise(() => {{}});
}}}};
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(graphics.PLAYWRIGHT_ENV, str(entry))
    provider = SvgKitMediaProvider({"scene": "<g/>"}, timeout_s=4)
    with pytest.raises(ProviderError, match="wall-clock limit") as error:
        provider.fetch("scene", 0, tmp_path, 64, 64)
    assert error.value.retryable
    pid = int(pid_path.read_text())  # ensures the deadline expired with a browser running
    try:
        deadline = time.monotonic() + 2
        while True:
            processes = subprocess.check_output(["ps", "-ax", "-o", "pgid=,state="], text=True)
            alive = [
                state
                for group, state in (row.split() for row in processes.splitlines())
                if int(group) == pid and not state.startswith("Z")
            ]
            if not alive:
                break
            assert time.monotonic() < deadline, f"Chromium process group {pid} survived timeout"
            time.sleep(0.02)
    except BaseException:
        # Clean up the test browser even when the assertion fails.
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise
