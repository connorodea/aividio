"""Isolated headless Chromium frame-by-frame capture helper (invoked via `proc.run_bounded`).

Communicates with Chromium strictly over `--remote-debugging-pipe` (FD 3 / FD 4, zero open network ports),
loads the self-contained HTML5 Canvas/SVG document from its local-SSD staged `file://` path under a
zero-network CSP + Chromium egress blackhole flags + CDP network URL blocks (avoiding Chromium's 2 MiB
`data:` URL navigation limit), captures CDP `Runtime.exceptionThrown` / `Log.entryAdded` / `console.error`
diagnostics, runs a fast pre-flight on frames `0` and `N//2` before full capture, and writes PNG frames
to a local-SSD staging directory.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_CHROMIUM_SANDBOX_FLAGS: tuple[str, ...] = (
    "--remote-debugging-pipe",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--font-render-hinting=none",
    "--disable-lcd-text",
    "--hide-scrollbars",
    "--mute-audio",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-features=Translate,MediaRouter,OptimizationHints,WebRtcHideLocalIpsWithMdns",
    # Zero-network egress blackhole (including loopback).
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--proxy-server=socks5://sandbox.invalid:1",
    "--proxy-bypass-list=<-loopback>",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--enforce-webrtc-ip-handling-policy",
)

_MAX_CAPTURED_DIAGNOSTICS = 20


def _format_exception_details(details: dict[str, Any]) -> str:
    exc = details.get("exception") or {}
    desc = str(exc.get("description") or exc.get("value") or details.get("text") or "Uncaught JS exception")
    line = details.get("lineNumber")
    col = details.get("columnNumber")
    loc = f" (line {line}:{col})" if isinstance(line, int) else ""
    return f"{desc.strip()}{loc}"[:500]


def _format_console_args(params: dict[str, Any]) -> str:
    parts: list[str] = []
    for arg in params.get("args") or []:
        if not isinstance(arg, dict):
            continue
        val = arg.get("description") if arg.get("description") is not None else arg.get("value")
        if val is None:
            val = arg.get("unserializableValue")
        if val is not None:
            parts.append(str(val))
    text = " ".join(parts).strip() or str(params.get("type") or "error")
    return text[:500]


def _format_log_entry(entry: dict[str, Any]) -> str:
    level = str(entry.get("level") or "info")
    source = str(entry.get("source") or "browser")
    text = str(entry.get("text") or "").strip()
    line_no = entry.get("lineNumber")
    loc = f" (line {line_no})" if isinstance(line_no, int) else ""
    return f"[{source}/{level}] {text}{loc}"[:500]


class _CaptureFailure(RuntimeError):
    """Structured failure raised by `capture_frames` with captured CDP diagnostics."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        exceptions: list[str] | None = None,
        console_errors: list[str] | None = None,
        log_entries: list[str] | None = None,
    ) -> None:
        self.base_message = message
        self.stage = stage
        self.exceptions = list(exceptions or [])
        self.console_errors = list(console_errors or [])
        self.log_entries = list(log_entries or [])
        parts = [message]
        if self.exceptions:
            parts.append("exceptions=" + "; ".join(self.exceptions[:3]))
        if self.console_errors:
            parts.append("console_errors=" + "; ".join(self.console_errors[:3]))
        super().__init__(" | ".join(parts))

    def to_report(self) -> dict[str, Any]:
        return {
            "error": self.base_message,
            "stage": self.stage,
            "exceptions": self.exceptions,
            "console_errors": self.console_errors,
            "log_entries": self.log_entries,
        }


class _CdpPipeClient:
    def __init__(self, write_fd: int, read_fd: int, proc: subprocess.Popen[bytes]) -> None:
        self._w = write_fd
        self._r = read_fd
        self._proc = proc
        self._buf = bytearray()
        self._next_id = 1
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.log_entries: list[str] = []
        self.load_event_fired: bool = False

    def _record_unique(self, target: list[str], item: str) -> None:
        if item and len(target) < _MAX_CAPTURED_DIAGNOSTICS and (not target or target[-1] != item):
            target.append(item)

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            self._record_unique(self.exceptions, _format_exception_details(details))
        elif method == "Runtime.consoleAPICalled":
            ctype = str(params.get("type") or "")
            if ctype in ("error", "assert"):
                self._record_unique(self.console_errors, f"[console.{ctype}] {_format_console_args(params)}")
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            formatted = _format_log_entry(entry)
            self._record_unique(self.log_entries, formatted)
            if str(entry.get("level") or "").lower() == "error":
                self._record_unique(self.console_errors, formatted)
        elif method == "Page.loadEventFired":
            self.load_event_fired = True

    def drain_events(self, wait_s: float = 0.05) -> None:
        """Consume any already-buffered or immediately arriving CDP events."""
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            while b"\0" in self._buf:
                idx = self._buf.index(b"\0")
                raw = bytes(self._buf[:idx])
                del self._buf[: idx + 1]
                if not raw:
                    continue
                msg = json.loads(raw.decode("utf-8", errors="replace"))
                if "id" not in msg:
                    self._handle_event(msg)
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            ready, _, _ = select.select([self._r], [], [], min(0.02, rem))
            if not ready:
                break
            chunk = os.read(self._r, 65536)
            if not chunk:
                break
            self._buf.extend(chunk)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        if session_id is not None:
            payload["sessionId"] = session_id
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\0"
        view = memoryview(encoded)
        sent = 0
        while sent < len(encoded):
            n = os.write(self._w, view[sent:])
            if n <= 0:
                raise RuntimeError("CDP pipe write failed")
            sent += n

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            while b"\0" in self._buf:
                idx = self._buf.index(b"\0")
                raw = bytes(self._buf[:idx])
                del self._buf[: idx + 1]
                if not raw:
                    continue
                msg = json.loads(raw.decode("utf-8", errors="replace"))
                if msg.get("id") == msg_id:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} error: {msg['error']}")
                    return msg
                if "id" not in msg:
                    self._handle_event(msg)
            remaining = max(0.02, deadline - time.monotonic())
            ready, _, _ = select.select([self._r], [], [], remaining)
            if not ready:
                if self._proc.poll() is not None:
                    break
                continue
            chunk = os.read(self._r, 65536)
            if not chunk:
                break
            self._buf.extend(chunk)
        stderr_tail = ""
        if self._proc.stderr is not None and self._proc.poll() is not None:
            with contextlib.suppress(OSError, ValueError):
                stderr_tail = self._proc.stderr.read().decode("utf-8", errors="replace")[-400:]
        raise TimeoutError(f"CDP {method} timed out after {timeout_s:.1f}s {stderr_tail}".strip())


def capture_frames(cfg: dict[str, Any]) -> int:
    executable = str(cfg["executable"])
    html_path = Path(cfg["html_path"])
    frames_dir = Path(cfg["frames_dir"])
    user_data_dir = Path(cfg["user_data_dir"])
    width = int(cfg["width"])
    height = int(cfg["height"])
    total_frames = max(1, int(cfg["total_frames"]))
    timeout_s = max(10.0, float(cfg.get("timeout_s", 120.0)))
    is_headless_shell = bool(cfg.get("is_headless_shell", False))
    preflight_only = bool(cfg.get("preflight_only", False))
    skip_preflight = bool(cfg.get("skip_preflight", False))

    frames_dir.mkdir(parents=True, exist_ok=True)
    user_data_dir.mkdir(parents=True, exist_ok=True)
    # Load the local-SSD staged HTML file via file:// URI instead of data:text/html;base64,...
    # Chromium enforces a hard 2 MiB URL limit (kMaxURLChars=2097152) on Page.navigate, which caused
    # scenes with large base images to abort with net::ERR_ABORTED and stay on about:blank.
    target_url = html_path.resolve().as_uri()

    argv = [executable]
    if not is_headless_shell:
        argv.append("--headless=new")
    argv.extend(_CHROMIUM_SANDBOX_FLAGS)
    argv.append(f"--user-data-dir={user_data_dir}")
    argv.append("about:blank")

    r_in0, w_in = os.pipe()
    r_out, w_out0 = os.pipe()
    # Keep the child's pipe ends above FD 4 so the shell redirect below cannot clobber them.
    r_in = fcntl.fcntl(r_in0, fcntl.F_DUPFD, 10)
    w_out = fcntl.fcntl(w_out0, fcntl.F_DUPFD, 10)
    os.close(r_in0)
    os.close(w_out0)
    # Chromium's --remote-debugging-pipe reads FD 3 and writes FD 4. A shell redirect places them there,
    # so no pre-exec hook is needed; start_new_session replaces setsid().
    wrapped = ["/bin/sh", "-c", f'exec "$@" 3<&{r_in} 4>&{w_out} {r_in}<&- {w_out}>&-', "sh", *argv]
    proc = subprocess.Popen(
        wrapped,
        pass_fds=(r_in, w_out),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    os.close(r_in)
    os.close(w_out)

    deadline = time.monotonic() + timeout_s
    try:
        cdp = _CdpPipeClient(w_in, r_out, proc)
        per_step_timeout = min(20.0, max(5.0, timeout_s / 3.0))

        created = cdp.call(
            "Target.createTarget",
            {"url": "about:blank", "width": width, "height": height},
            timeout_s=per_step_timeout,
        )
        target_id = created["result"]["targetId"]
        attached = cdp.call(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            timeout_s=per_step_timeout,
        )
        sid = attached["result"]["sessionId"]

        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
            session_id=sid,
            timeout_s=per_step_timeout,
        )
        cdp.call("Page.enable", session_id=sid, timeout_s=per_step_timeout)
        with contextlib.suppress(RuntimeError):
            cdp.call("Runtime.enable", session_id=sid, timeout_s=5.0)
        with contextlib.suppress(RuntimeError):
            cdp.call("Log.enable", session_id=sid, timeout_s=5.0)
        with contextlib.suppress(RuntimeError):
            cdp.call("Network.enable", session_id=sid, timeout_s=5.0)
            # Block every network scheme; local staged file:// assets remain readable offline.
            cdp.call(
                "Network.setBlockedURLs",
                {"urls": ["http://*", "https://*", "ws://*", "wss://*", "ftp://*"]},
                session_id=sid,
                timeout_s=5.0,
            )

        nav = cdp.call("Page.navigate", {"url": target_url}, session_id=sid, timeout_s=per_step_timeout)
        nav_err = (nav.get("result") or {}).get("errorText")
        if nav_err:
            cdp.drain_events(0.05)
            raise _CaptureFailure(
                f"Page.navigate failed ({nav_err}) for {html_path.name}",
                stage="navigate",
                exceptions=cdp.exceptions,
                console_errors=cdp.console_errors,
                log_entries=cdp.log_entries,
            )

        # Wait until our sandboxed runtime registers `window.__vsRenderFrame`.
        # Fail fast if a JS exception prevented registration or if the document finished loading without registering.
        ready_deadline = min(deadline, time.monotonic() + 10.0)
        complete_since: float | None = None
        while time.monotonic() < ready_deadline:
            ev = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "({ready: document.readyState, hasFn: typeof window.__vsRenderFrame === 'function'})"
                    ),
                    "returnByValue": True,
                },
                session_id=sid,
                timeout_s=5.0,
            )
            state = ev.get("result", {}).get("result", {}).get("value") or {}
            if state.get("hasFn") is True:
                break
            cdp.drain_events(0.02)
            if cdp.exceptions:
                raise _CaptureFailure(
                    f"Sandboxed scene HTML failed to register window.__vsRenderFrame: {cdp.exceptions[0]}",
                    stage="register",
                    exceptions=cdp.exceptions,
                    console_errors=cdp.console_errors,
                    log_entries=cdp.log_entries,
                )
            if state.get("ready") == "complete" and cdp.load_event_fired:
                now = time.monotonic()
                if complete_since is None:
                    complete_since = now
                elif now - complete_since >= 0.5:
                    cdp.drain_events(0.05)
                    raise _CaptureFailure(
                        "Sandboxed scene HTML failed to register window.__vsRenderFrame",
                        stage="register",
                        exceptions=cdp.exceptions,
                        console_errors=cdp.console_errors,
                        log_entries=cdp.log_entries,
                    )
            time.sleep(0.02)
        else:
            cdp.drain_events(0.05)
            raise _CaptureFailure(
                "Sandboxed scene HTML failed to register window.__vsRenderFrame",
                stage="register",
                exceptions=cdp.exceptions,
                console_errors=cdp.console_errors,
                log_entries=cdp.log_entries,
            )

        # Wait for document fonts and any staged <img> elements (e.g. #base-image) to decode before rendering.
        with contextlib.suppress(RuntimeError, TimeoutError):
            cdp.call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "Promise.all(["
                        "document.fonts ? document.fonts.ready.catch(() => {}) : Promise.resolve(),"
                        "...Array.from(document.images || []).map((img) => "
                        "img.complete "
                        "? (img.decode ? img.decode().catch(() => {}) : Promise.resolve()) "
                        ": new Promise((res) => {"
                        "img.addEventListener('load', () => "
                        "(img.decode ? img.decode().catch(() => {}).then(res) : res()), {once: true});"
                        "img.addEventListener('error', () => res(), {once: true});"
                        "}))"
                        "]).then(() => true)"
                    ),
                    "awaitPromise": True,
                },
                session_id=sid,
                timeout_s=5.0,
            )

        # Pre-flight: verify frame 0 and frame N//2 execute cleanly before spending time capturing all PNGs.
        if not skip_preflight:
            cdp.drain_events(0.02)
            if cdp.exceptions:
                raise _CaptureFailure(
                    f"Pre-flight uncaught JS exception during load: {cdp.exceptions[0]}",
                    stage="preflight",
                    exceptions=cdp.exceptions,
                    console_errors=cdp.console_errors,
                    log_entries=cdp.log_entries,
                )
            preflight_indices = [0] if total_frames <= 1 else [0, total_frames // 2]
            for pf_idx in preflight_indices:
                rem = deadline - time.monotonic()
                if rem <= 0.5:
                    raise TimeoutError(f"Chromium pre-flight exceeded {timeout_s:.1f}s limit at frame {pf_idx}")
                prev_exc_n = len(cdp.exceptions)
                ev = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": f"window.__vsRenderFrame({pf_idx})",
                        "awaitPromise": True,
                    },
                    session_id=sid,
                    timeout_s=min(10.0, rem),
                )
                cdp.drain_events(0.02)
                exc = ev.get("result", {}).get("exceptionDetails")
                if exc:
                    desc = _format_exception_details(exc)
                    cdp._record_unique(cdp.exceptions, desc)
                    raise _CaptureFailure(
                        f"Pre-flight JS error at frame {pf_idx}: {desc[:400]}",
                        stage="preflight",
                        exceptions=cdp.exceptions,
                        console_errors=cdp.console_errors,
                        log_entries=cdp.log_entries,
                    )
                if len(cdp.exceptions) > prev_exc_n:
                    raise _CaptureFailure(
                        f"Pre-flight uncaught JS exception at frame {pf_idx}: {cdp.exceptions[prev_exc_n][:400]}",
                        stage="preflight",
                        exceptions=cdp.exceptions,
                        console_errors=cdp.console_errors,
                        log_entries=cdp.log_entries,
                    )

        meta_report = cfg.get("meta_report_path")

        def _write_runtime_meta() -> None:
            if not meta_report:
                return
            defects: list[str] = []
            details: list[str] = []
            with contextlib.suppress(RuntimeError, TimeoutError):
                ev_meta = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "({defects: Array.isArray(window.__VS_DEFECTS__) ? window.__VS_DEFECTS__ : [], "
                            "details: Array.isArray(window.__VS_DEFECT_DETAILS__) ? window.__VS_DEFECT_DETAILS__ : []})"
                        ),
                        "returnByValue": True,
                    },
                    session_id=sid,
                    timeout_s=5.0,
                )
                val = ev_meta.get("result", {}).get("result", {}).get("value") or {}
                if isinstance(val, dict):
                    defects = [str(x) for x in (val.get("defects") or []) if str(x).strip()]
                    details = [str(x) for x in (val.get("details") or []) if str(x).strip()]
            with contextlib.suppress(OSError):
                Path(str(meta_report)).write_text(
                    json.dumps({"runtime_defects": defects, "runtime_defect_details": details}, indent=2),
                    encoding="utf-8",
                )

        if preflight_only:
            _write_runtime_meta()
            return 0

        for frame_idx in range(total_frames):
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                raise TimeoutError(f"Chromium frame capture exceeded {timeout_s:.1f}s limit at frame {frame_idx}")
            prev_exc_n = len(cdp.exceptions)
            ev = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": f"window.__vsRenderFrame({frame_idx})",
                    "awaitPromise": True,
                },
                session_id=sid,
                timeout_s=min(15.0, rem),
            )
            exc = ev.get("result", {}).get("exceptionDetails")
            if exc:
                cdp.drain_events(0.02)
                desc = _format_exception_details(exc)
                cdp._record_unique(cdp.exceptions, desc)
                raise _CaptureFailure(
                    f"Scene JS error at frame {frame_idx}: {desc[:400]}",
                    stage="capture",
                    exceptions=cdp.exceptions,
                    console_errors=cdp.console_errors,
                    log_entries=cdp.log_entries,
                )
            if len(cdp.exceptions) > prev_exc_n:
                raise _CaptureFailure(
                    f"Scene uncaught JS exception at frame {frame_idx}: {cdp.exceptions[prev_exc_n][:400]}",
                    stage="capture",
                    exceptions=cdp.exceptions,
                    console_errors=cdp.console_errors,
                    log_entries=cdp.log_entries,
                )

            shot = cdp.call(
                "Page.captureScreenshot",
                {"format": "png", "fromSurface": True},
                session_id=sid,
                timeout_s=min(15.0, rem),
            )
            png_bytes = base64.b64decode(shot["result"]["data"])
            (frames_dir / f"frame_{frame_idx:06d}.png").write_bytes(png_bytes)

        _write_runtime_meta()
        return total_frames
    finally:
        with contextlib.suppress(OSError):
            os.close(w_in)
        with contextlib.suppress(OSError):
            os.close(r_out)
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=3.0)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("usage: _chromium_capture.py <config.json>\n")
        return 2
    cfg: dict[str, Any] = {}
    try:
        cfg = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        count = capture_frames(cfg)
        sys.stdout.write(json.dumps({"captured_frames": count}) + "\n")
        return 0
    except _CaptureFailure as exc:
        err_report = cfg.get("error_report_path")
        if err_report:
            with contextlib.suppress(OSError):
                Path(str(err_report)).write_text(json.dumps(exc.to_report(), indent=2), encoding="utf-8")
        sys.stderr.write(f"chromium_capture_error: {exc}\n")
        return 1
    except Exception as exc:
        err_report = cfg.get("error_report_path")
        if err_report:
            with contextlib.suppress(OSError):
                Path(str(err_report)).write_text(
                    json.dumps(
                        {
                            "error": str(exc),
                            "stage": "capture",
                            "exceptions": [],
                            "console_errors": [],
                            "log_entries": [],
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
        sys.stderr.write(f"chromium_capture_error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
