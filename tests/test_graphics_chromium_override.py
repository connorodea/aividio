"""The optional operator browser override must reach both Node launch paths."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

CAPTURE = Path(__file__).resolve().parents[1] / "src/video_studio/graphics/capture.mjs"


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("mode", ["probe", "stream", "still", "size_refusal"])
def test_node_launch_paths_use_same_browser_selection(tmp_path, override, mode):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    executable = str(tmp_path / "browser") if override else None
    module = tmp_path / "playwright.mjs"
    trace = tmp_path / "calls.json"
    module.write_text(
        "const expected = " + json.dumps(executable) + ";\n"
        "const mode = " + json.dumps(mode) + ";\n"
        "const trace = " + json.dumps(str(trace)) + ";\n"
        """
import fs from 'node:fs';
export const chromium = {async launch(options) {
  const actual = options.executablePath ?? null;
  if (actual !== expected) throw new Error(`unexpected executable: ${actual}`);
  const still = mode === 'still' || mode === 'size_refusal';
  const flags = ['--host-resolver-rules=MAP * ~NOTFOUND',
    '--proxy-server=socks5://sandbox.invalid:1', '--proxy-bypass-list=<-loopback>'];
  if (!options.headless || flags.some(flag => !options.args.includes(flag))) {
    throw new Error('launch isolation changed');
  }
  if (still && (options.handleSIGTERM !== false ||
      !options.args.includes('--js-flags=--max-old-space-size=128'))) {
    throw new Error('still process or heap limit changed');
  }
  let init = 0;
  const seeks = [];
  const noop = async () => {};
  const page = {on(){}, setContent: noop, evaluate: async (_fn, time) => {
      if (time !== undefined) seeks.push(time);
    },
    screenshot: async () => Buffer.from('frame')};
  return {on(){}, close: async () => {
    fs.writeFileSync(trace, JSON.stringify({init, seeks}));
  }, newContext: async () => ({
    on(){}, setDefaultTimeout(){}, setDefaultNavigationTimeout(){},
    newPage: async () => page, addInitScript: async () => { init++; }, route: noop,
  })};
}};
""",
        encoding="utf-8",
    )
    if mode == "probe":
        probe = [node, str(CAPTURE), "--probe", str(module)]
        if executable is not None:
            probe.append(executable)
        assert subprocess.run(probe, check=True, capture_output=True, timeout=20).stdout == b"ok\n"
        assert json.loads(trace.read_text()) == {"init": 0, "seeks": []}
        return
    config = tmp_path / "config.json"
    cfg = {
        "html": "<p>fixture</p>",
        "width": 16,
        "height": 16,
        "timeoutMs": 5000,
        "playwright": str(module),
        "chromiumExecutable": executable,
    }
    out = tmp_path / "still.png"
    if mode == "stream":
        cfg.update(initScript="", fps=12, frames=2, transparent=False)
    else:
        cfg["still"] = {"path": str(out), "maxBytes": 4 if mode == "size_refusal" else 5}
    config.write_text(json.dumps(cfg), encoding="utf-8")
    result = subprocess.run([node, str(CAPTURE), str(config)], capture_output=True, timeout=20)
    if mode == "size_refusal":
        assert result.returncode != 0
        assert b"PNG exceeds 4 byte limit" in result.stderr
        assert not out.exists()
    else:
        assert result.returncode == 0, result.stderr
    if mode == "stream":
        assert result.stdout == (struct.pack(">I", 5) + b"frame") * 2
        assert not out.exists()
    else:
        assert result.stdout == b""
        if mode == "still":
            assert out.read_bytes() == b"frame"
    assert json.loads(trace.read_text()) == {
        "init": int(mode == "stream"),
        "seeks": [0, 1 / 12] if mode == "stream" else [],
    }


def test_operator_override_validates_absolute_executable(tmp_path, monkeypatch):
    from video_studio.graphics import render as graphics

    monkeypatch.delenv("VS_CHROMIUM_EXECUTABLE", raising=False)
    assert graphics._chromium_executable() is None
    executable = tmp_path / "browser"
    executable.write_text("fixture", encoding="utf-8")
    executable.chmod(0o600)
    for path in ("relative", str(tmp_path), str(executable), str(tmp_path / "missing")):
        monkeypatch.setenv("VS_CHROMIUM_EXECUTABLE", path)
        with pytest.raises(ValueError, match="VS_CHROMIUM_EXECUTABLE"):
            graphics._chromium_executable()
        ok, reason = graphics.browser_status()
        assert not ok and "VS_CHROMIUM_EXECUTABLE" in reason
    executable.chmod(0o700)
    monkeypatch.setenv("VS_CHROMIUM_EXECUTABLE", str(executable))
    assert graphics._chromium_executable() == executable.resolve()


@pytest.mark.skipif(os.name != "posix", reason="POSIX execute-bit contract")
@pytest.mark.parametrize(("mode", "effective_access"), [(0o600, True), (0o700, False)])
def test_operator_override_requires_mode_bits_and_effective_access(tmp_path, monkeypatch, mode, effective_access):
    from video_studio.graphics import render as graphics

    executable = tmp_path / "browser"
    executable.write_text("fixture", encoding="utf-8")
    executable.chmod(mode)
    monkeypatch.setenv("VS_CHROMIUM_EXECUTABLE", str(executable))
    actual_access = os.access

    def access(path, mode):
        return effective_access if os.fspath(path) == str(executable) else actual_access(path, mode)

    monkeypatch.setattr(graphics.os, "access", access)
    with pytest.raises(ValueError, match="VS_CHROMIUM_EXECUTABLE"):
        graphics._chromium_executable()
    ok, reason = graphics.browser_status()
    assert not ok and "VS_CHROMIUM_EXECUTABLE" in reason


def test_browser_probe_cache_distinguishes_operator_binary(tmp_path, monkeypatch):
    from video_studio.graphics import render as graphics

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    module = tmp_path / "playwright.mjs"
    module.write_text("// fixture", encoding="utf-8")
    monkeypatch.setenv("VS_PLAYWRIGHT_MODULE", str(module))
    calls = []

    def probe(*args):
        calls.append(args)
        return True, ""

    monkeypatch.setattr(graphics, "_probe_browser", probe)
    for name in ("one", "two"):
        executable = tmp_path / name
        executable.write_text("fixture", encoding="utf-8")
        executable.chmod(0o700)
        monkeypatch.setenv("VS_CHROMIUM_EXECUTABLE", str(executable))
        assert graphics.browser_status() == (True, "")
        assert calls[-1][-2:] == (str(executable.resolve()), executable.stat().st_mtime_ns)
    assert calls[0] != calls[1]
