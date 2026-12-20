"""A transient Chromium compositor error must not advance or duplicate the requested frame."""

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from video_studio.graphics import render as graphics

CAPTURE_ERROR = "page.screenshot: Protocol error (Page.captureScreenshot): Unable to capture screenshot"
MODULE = """
import fs from "node:fs";
const { fault, failAt, captureError } = JSON.parse(fs.readFileSync(new URL("./fault.json", import.meta.url)));
const record = event => fs.appendFileSync(new URL("./events", import.meta.url), JSON.stringify(event) + "\\n");
const noop = () => {};
let calls = 0, frame = 0;
const page = {
  on: noop, setContent: noop, isClosed: () => fault === "closed",
  evaluate: async (_fn, time) => {
    if (time !== undefined) { frame++; record(["seek", time]); }
  },
  screenshot: async () => {
    calls++; record(["capture", frame]);
    if (calls === failAt || (fault === "persistent" && calls > failAt)) {
      if (fault === "other") throw new Error("page.screenshot: Timeout 1000ms exceeded");
      throw new Error(captureError + "\\nCall log:");
    }
    return Buffer.from([frame]);
  },
};
const context = {on: noop, newPage: async () => page, addInitScript: noop, route: noop,
  setDefaultTimeout: noop, setDefaultNavigationTimeout: noop};
export const chromium = {launch: async () => ({on: noop, close: async () => {}, newContext: async () => context})};
"""


@pytest.mark.parametrize(
    ("mode", "fault", "expected_captures", "success"),
    [
        ("stream", "once", [1, 2, 2, 3], True),
        ("still", "once", [0, 0], True),
        ("probe", "once", [0, 0], True),
        ("stream", "other", [1, 2], False),
        ("stream", "closed", [1, 2], False),
        ("still", "persistent", [0, 0], False),
    ],
)
def test_screenshot_recovery(tmp_path: Path, mode, fault, expected_captures, success):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    module = tmp_path / "playwright.mjs"
    module.write_text(MODULE)
    (tmp_path / "fault.json").write_text(
        json.dumps({"fault": fault, "failAt": 2 if mode == "stream" else 1, "captureError": CAPTURE_ERROR})
    )
    target = tmp_path / "still.png"
    if mode == "probe":
        args = ["--probe", str(module)]
    else:
        cfg = {"html": "<p>frame</p>", "playwright": str(module), "width": 16, "height": 16, "timeoutMs": 5000}
        if mode == "still":
            target.write_bytes(b"previous")
            cfg["still"] = {"path": str(target), "maxBytes": 16}
        else:
            cfg.update(initScript="", fps=2, frames=3, transparent=False)
        config = tmp_path / "config.json"
        config.write_text(json.dumps(cfg))
        args = [str(config)]

    result = subprocess.run([node, str(graphics.CAPTURE_JS), *args], capture_output=True, timeout=20)
    events = [json.loads(line) for line in (tmp_path / "events").read_text().splitlines()]
    assert (result.returncode == 0) == success, result.stderr
    assert [value for name, value in events if name == "capture"] == expected_captures
    seeks = [value for name, value in events if name == "seek"]
    if mode == "stream":
        assert seeks == ([0, 0.5, 1] if success else [0, 0.5])
        delivered = [1, 2, 3] if success else [1]
        assert result.stdout == b"".join(struct.pack(">IB", 1, frame) for frame in delivered)
    else:
        assert not seeks
        assert result.stdout == (b"ok\n" if mode == "probe" else b"")
        if mode == "still":
            assert target.read_bytes() == (b"\x00" if success else b"previous")
    if not success:
        expected = "Timeout 1000ms exceeded" if fault == "other" else CAPTURE_ERROR
        assert expected.encode() in result.stderr
