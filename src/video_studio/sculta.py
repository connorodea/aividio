"""Thin, sandboxed client for Sculta — external GPL-3.0 pure-Rust 3D modeling engine.

LICENSE BOUNDARY (GPL-3.0):
  Video Studio NEVER vendors, copies, links, or imports Sculta source code.
  Sculta is invoked strictly as an unmodified external executable (native pinned
  release binary or pinned ``sculta-3d`` npm WASM CLI via Node) in a sandboxed
  subprocess over CLI/stdin, or as a separate ``sculta-server`` process over HTTP.
  See THIRD_PARTY_NOTICES.md and docs/3D.md for pinned versions and checksums.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

PINNED_VERSION = "0.4.6"
PINNED_TAG = f"v{PINNED_VERSION}"
PINNED_NPM_PACKAGE = f"sculta-3d@{PINNED_VERSION}"
PINNED_NPM_SHA256 = "b9b839d7802572881ad0e5f0371e60c4f2e6b358c25f07c55e58190100a53420"
PINNED_LINUX_X86_64_SHA256 = "28716daf052b2cbb61773b75af420fb7f5ccf04e3617fb230baa583d2966fcd4"
PINNED_LINUX_AARCH64_SHA256 = "834b47f404d839d8c5e87c5c0948fba8868d5cf6e2d9c7588976b7ae2a8a8e51"

SCULTA_BIN_ENV = "VS_SCULTA_BIN"
SCULTA_SERVER_ENV = "VS_SCULTA_SERVER_URL"

MAX_PIPE_BYTES = 256 * 1024
MAX_OUTPUT_FILE_BYTES = 64 * 1024 * 1024
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 256 * 1024
# Three artifacts of at most MAX_OUTPUT_FILE_BYTES each, base64-encoded, plus JSON overhead.
MAX_SERVER_RESPONSE_BYTES = (4 * 3 * MAX_OUTPUT_FILE_BYTES) // 3 + 1024 * 1024
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 300.0
DEFAULT_MEMORY_LIMIT_MB = 512

MESH_OUTPUTS = frozenset({"glb", "obj", "stl", "3mf", "step"})
VALID_OUTPUTS = MESH_OUTPUTS | frozenset({"png", "svg"})
VALID_VIEWS = frozenset({"quad", "front", "back", "right", "left", "top", "iso"})
VALID_UNITS = frozenset({"m", "cm", "mm", "um", "in", "ft"})


class ScultaError(RuntimeError):
    """Base error for Sculta execution or input validation failures."""


class ScultaUnavailableError(ScultaError):
    """Raised when no external Sculta executable or sculta-server is configured/available."""


class ScultaStrictError(ScultaError):
    """Raised when Sculta rejects non-manifold / non-watertight geometry under strict=True."""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {}


class ScultaTimeoutError(ScultaError):
    """Raised when a Sculta evaluation exceeds its wall-clock time limit."""


@dataclass(frozen=True)
class ScultaCommand:
    argv: tuple[str, ...]
    runner: str
    uses_node: bool = False


@dataclass(frozen=True)
class ScultaEvalResult:
    """Structured result of evaluating a Sculta-Pipe script."""

    ok: bool
    runner: str
    outputs: dict[str, bytes] = field(default_factory=dict)
    output_paths: dict[str, Path] = field(default_factory=dict)
    inspect: dict[str, Any] = field(default_factory=dict)
    lint: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


def _node_path() -> str | None:
    return shutil.which("node")


def _cached_npm_sculta() -> Path | None:
    """Locate a pinned local npm cache install of sculta-3d without touching the network."""
    home = os.environ.get("HOME")
    if not home:
        return None
    npx_root = Path(home) / ".npm" / "_npx"
    if not npx_root.is_dir():
        return None
    try:
        candidates = sorted(npx_root.glob("*/node_modules/sculta-3d/package.json"))
    except OSError:
        return None
    for pkg_json in candidates:
        try:
            meta = json.loads(pkg_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("name") == "sculta-3d" and meta.get("version") == PINNED_VERSION:
            entry = pkg_json.parent / "bin" / "sculta.mjs"
            if entry.is_file():
                return entry
    return None


def _resolve_command(*, memory_limit_mb: int = DEFAULT_MEMORY_LIMIT_MB) -> ScultaCommand | None:
    """Find the external unmodified Sculta executable without performing network I/O."""
    override = os.environ.get(SCULTA_BIN_ENV, "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise ScultaUnavailableError(f"{SCULTA_BIN_ENV} does not point to an existing file: {override}")
        resolved = path.resolve()
        if resolved.suffix in {".mjs", ".js"}:
            node = _node_path()
            if node is None:
                raise ScultaUnavailableError(f"{SCULTA_BIN_ENV} points to a JS module but `node` is not on PATH")
            return ScultaCommand(
                argv=(node, f"--max-old-space-size={memory_limit_mb}", str(resolved)),
                runner=f"sculta-js ({resolved})",
                uses_node=True,
            )
        if not os.access(resolved, os.X_OK):
            raise ScultaUnavailableError(f"{SCULTA_BIN_ENV} is not executable: {override}")
        return ScultaCommand(argv=(str(resolved),), runner=f"sculta ({resolved})", uses_node=False)

    for name in ("sculta", "sculta-3d"):
        found = shutil.which(name)
        if found:
            resolved = Path(found).resolve()
            uses_node = resolved.suffix in {".mjs", ".js"}
            if uses_node:
                node = _node_path()
                if node is None:
                    continue
                return ScultaCommand(
                    argv=(node, f"--max-old-space-size={memory_limit_mb}", str(resolved)),
                    runner=f"{name} ({resolved})",
                    uses_node=True,
                )
            return ScultaCommand(argv=(str(resolved),), runner=f"{name} ({resolved})", uses_node=False)

    for docker_bin in (Path("/opt/sculta/bin/sculta"), Path("/opt/sculta/node_modules/.bin/sculta")):
        if docker_bin.is_file() and os.access(docker_bin, os.X_OK):
            resolved = docker_bin.resolve()
            uses_node = resolved.suffix in {".mjs", ".js"}
            if uses_node:
                node = _node_path()
                if node is None:
                    continue
                return ScultaCommand(
                    argv=(node, f"--max-old-space-size={memory_limit_mb}", str(resolved)),
                    runner=f"sculta-opt ({resolved})",
                    uses_node=True,
                )
            return ScultaCommand(argv=(str(resolved),), runner=f"sculta-opt ({resolved})", uses_node=False)

    cached = _cached_npm_sculta()
    if cached is not None:
        node = _node_path()
        if node is not None:
            return ScultaCommand(
                argv=(node, f"--max-old-space-size={memory_limit_mb}", str(cached)),
                runner=f"{PINNED_NPM_PACKAGE} ({cached})",
                uses_node=True,
            )
    return None


def _server_url() -> str | None:
    raw = os.environ.get(SCULTA_SERVER_ENV, "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ScultaUnavailableError(f"{SCULTA_SERVER_ENV} must be a valid http(s) URL")
    return raw.rstrip("/")


def available() -> tuple[bool, str]:
    """Report whether Sculta is installed and ready to run.

    Returns ``(True, detail)`` when an external Sculta binary, cached pinned
    ``sculta-3d`` package, or configured ``sculta-server`` URL is available;
    otherwise ``(False, actionable_reason)``.
    """
    try:
        server = _server_url()
    except ScultaUnavailableError as exc:
        return False, str(exc)
    if server is not None:
        return True, f"sculta-server ({server})"
    try:
        cmd = _resolve_command()
    except ScultaUnavailableError as exc:
        return False, str(exc)
    if cmd is None:
        return (
            False,
            f"Sculta executable not found. Install pinned Sculta {PINNED_TAG} "
            f"(or `npm install -g {PINNED_NPM_PACKAGE}`) or set {SCULTA_BIN_ENV} / {SCULTA_SERVER_ENV}. "
            "See docs/3D.md.",
        )
    return True, cmd.runner


def _validate_pipe_source(pipe_source: str) -> str:
    if not isinstance(pipe_source, str):
        raise ValueError("pipe_source must be a string")
    if "\x00" in pipe_source:
        raise ValueError("pipe_source must not contain NUL bytes")
    encoded = pipe_source.encode("utf-8")
    if not pipe_source.strip():
        raise ValueError("pipe_source must not be empty")
    if len(encoded) > MAX_PIPE_BYTES:
        raise ValueError(f"pipe_source exceeds {MAX_PIPE_BYTES} bytes")
    return pipe_source


def _normalize_outputs(outputs: Sequence[str]) -> tuple[str | None, bool, bool]:
    seen: list[str] = []
    for raw in outputs:
        ext = str(raw).strip().lower().lstrip(".")
        if ext not in VALID_OUTPUTS:
            raise ValueError(f"unsupported output {raw!r}; choose from {', '.join(sorted(VALID_OUTPUTS))}")
        if ext not in seen:
            seen.append(ext)
    mesh_formats = [ext for ext in seen if ext in MESH_OUTPUTS]
    if len(mesh_formats) > 1:
        raise ValueError(f"at most one mesh output format per eval call; got {', '.join(mesh_formats)}")
    mesh_ext = mesh_formats[0] if mesh_formats else None
    return mesh_ext, "png" in seen, "svg" in seen


def _sandbox_env(work_dir: Path) -> dict[str, str]:
    """Minimal environment: strips parent secrets and blackholes proxy egress (not a network boundary)."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(work_dir),
        "TMPDIR": str(work_dir),
        "LANG": "en_US.UTF-8",
        "HTTP_PROXY": "http://127.0.0.1:0",
        "HTTPS_PROXY": "http://127.0.0.1:0",
        "ALL_PROXY": "http://127.0.0.1:0",
        "NO_PROXY": "",
    }


# Runs in a fresh isolated interpreter, applies rlimits, then replaces itself with the Sculta command. This keeps
# the parent process free of fork-time callbacks, which are not safe in a multi-threaded API worker.
_LIMIT_LAUNCHER = """
import os, resource, sys
cpu, fsize, mem, cap_as = (int(v) for v in sys.argv[1:5])
argv = sys.argv[5:]

def _cap(which, want):
    try:
        _, hard = resource.getrlimit(which)
        new_hard = want if hard == resource.RLIM_INFINITY else min(want, hard)
        resource.setrlimit(which, (min(want, new_hard), new_hard))
    except (OSError, ValueError):
        pass

_cap(resource.RLIMIT_CPU, cpu)
_cap(resource.RLIMIT_FSIZE, fsize)
if cap_as:
    _cap(resource.RLIMIT_AS, mem)
os.execvp(argv[0], argv)
"""


def _sandboxed_argv(cmd_argv: Sequence[str], *, cpu_seconds: int, memory_limit_mb: int, uses_node: bool) -> list[str]:
    apply_as = sys.platform.startswith("linux") and not uses_node
    return [
        sys.executable,
        "-I",
        "-c",
        _LIMIT_LAUNCHER,
        str(cpu_seconds),
        str(MAX_OUTPUT_FILE_BYTES),
        str(memory_limit_mb * 1024 * 1024),
        "1" if apply_as else "0",
        *cmd_argv,
    ]


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        proc.kill()


def _pump_capped(stream: Any, cap: int, sink: dict[str, tuple[bytes, bool]], key: str, proc: Any) -> None:
    """Read a child pipe up to ``cap`` bytes; on overflow kill the whole process group and stop reading."""
    buf = bytearray()
    overflow = False
    try:
        fd = stream.fileno()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            if len(buf) + len(chunk) > cap:
                overflow = True
                _kill_group(proc)
                break
            buf.extend(chunk)
    except OSError:
        pass
    finally:
        sink[key] = (bytes(buf), overflow)


def _communicate_capped(proc: subprocess.Popen[bytes], data: bytes, *, timeout: float) -> tuple[bytes, bytes]:
    """Feed stdin and collect stdout/stderr with byte caps so a noisy child cannot exhaust the parent."""
    sink: dict[str, tuple[bytes, bool]] = {}

    def _feed() -> None:
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.write(data)
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()

    readers = [
        threading.Thread(target=_feed, daemon=True),
        threading.Thread(target=_pump_capped, args=(proc.stdout, MAX_STDOUT_BYTES, sink, "stdout", proc), daemon=True),
        threading.Thread(target=_pump_capped, args=(proc.stderr, MAX_STDERR_BYTES, sink, "stderr", proc), daemon=True),
    ]
    for thread in readers:
        thread.start()
    deadline = time.monotonic() + timeout
    for thread in readers:
        thread.join(max(0.0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in readers):
        _kill_group(proc)
        for thread in readers:
            thread.join(2.0)
        raise ScultaTimeoutError(f"sculta eval timed out after {timeout:g}s")
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2.0)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    stdout, stdout_over = sink.get("stdout", (b"", False))
    stderr, stderr_over = sink.get("stderr", (b"", False))
    if stdout_over:
        raise ScultaError("sculta stdout exceeded maximum size")
    if stderr_over:
        raise ScultaError("sculta stderr exceeded maximum size")
    return stdout, stderr


def _parse_json_stdout(raw_bytes: bytes) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Fallback: scan the last JSON object line if a runtime banner preceded it.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        else:
            raise ScultaError(f"sculta returned non-JSON output: {text[:300]}") from None
    if not isinstance(parsed, dict):
        raise ScultaError("sculta JSON output must be an object")
    return parsed


def _split_inspect_and_lint(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    lint_raw = payload.get("lint")
    lint_data = dict(lint_raw) if isinstance(lint_raw, dict) else {}
    inspect_data = {
        key: payload[key] for key in ("ok", "elapsed_ms", "parts", "diff", "warnings", "text") if key in payload
    }
    return inspect_data, lint_data


def _eval_via_server(
    server_url: str,
    pipe_source: str,
    *,
    mesh_ext: str | None,
    want_png: bool,
    want_svg: bool,
    strict: bool,
    critique: bool,
    scene: bool,
    view: str,
    size: int,
    unit: str,
    timeout: float,
    out_dir: Path | None,
) -> ScultaEvalResult:
    """Call an external, operator-run sculta-server process over HTTP (no GPL code imported)."""
    body: dict[str, Any] = {
        "source": pipe_source,
        "strict": strict,
        "critique": critique,
        "scene": scene,
        "view": view,
        "size": size,
        "unit": unit,
        "outputs": [x for x in (mesh_ext, "png" if want_png else None, "svg" if want_svg else None) if x],
    }
    try:
        with httpx.Client(timeout=timeout) as http, http.stream("POST", f"{server_url}/eval", json=body) as resp:
            status = resp.status_code
            raw = _read_capped(resp.iter_bytes(), MAX_SERVER_RESPONSE_BYTES)
    except httpx.TimeoutException as exc:
        raise ScultaTimeoutError(f"sculta-server timed out after {timeout:g}s") from exc
    except httpx.HTTPError as exc:
        raise ScultaUnavailableError(f"sculta-server request failed: {exc}") from exc
    if status >= 400:
        raise ScultaError(f"sculta-server returned HTTP {status}: {raw[:300].decode('utf-8', errors='replace')}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScultaError("sculta-server returned invalid JSON payload") from exc
    if not isinstance(payload, dict):
        raise ScultaError("sculta-server returned invalid JSON payload")
    if not payload.get("ok", False):
        msg = str(payload.get("error") or "sculta-server eval failed")
        raise ScultaError(msg)
    import base64

    outputs: dict[str, bytes] = {}
    artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else {}
    for ext in (mesh_ext, "png" if want_png else None, "svg" if want_svg else None):
        if ext is None:
            continue
        encoded = artifacts.get(ext) or artifacts.get(f"{ext}_b64")
        if isinstance(encoded, str):
            if len(encoded) > (4 * MAX_OUTPUT_FILE_BYTES) // 3 + 4:
                raise ScultaError(f"sculta-server {ext} artifact exceeds maximum size")
            decoded = base64.b64decode(encoded)
            if not 0 < len(decoded) <= MAX_OUTPUT_FILE_BYTES:
                raise ScultaError(f"sculta-server {ext} artifact size out of bounds ({len(decoded)} bytes)")
            outputs[ext] = decoded
    output_paths = _write_outputs(outputs, out_dir)
    inspect_data, lint_data = _split_inspect_and_lint(payload)
    return ScultaEvalResult(
        ok=True,
        runner=f"sculta-server ({server_url})",
        outputs=outputs,
        output_paths=output_paths,
        inspect=inspect_data,
        lint=lint_data,
        raw=payload,
    )


def _read_capped(chunks: Any, cap: int) -> bytes:
    buf = bytearray()
    for chunk in chunks:
        buf.extend(chunk)
        if len(buf) > cap:
            raise ScultaError("sculta-server response exceeded maximum size")
    return bytes(buf)


def _write_outputs(outputs: dict[str, bytes], out_dir: Path | None) -> dict[str, Path]:
    if out_dir is None:
        return {}
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for ext, data in outputs.items():
        target = out_dir / f"model.{ext}"
        fd, staging_raw = tempfile.mkstemp(prefix=f".model-{ext}.", suffix=".tmp", dir=out_dir)
        staging = Path(staging_raw)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)
        paths[ext] = target
    return paths


def eval(  # noqa: A001 - matches required public API `sculta.eval(...)`
    pipe_source: str,
    *,
    outputs: Sequence[str] = ("glb", "png", "svg"),
    strict: bool = True,
    critique: bool = False,
    scene: bool = False,
    view: str = "quad",
    size: int = 512,
    unit: str = "m",
    timeout: float = DEFAULT_TIMEOUT_S,
    memory_limit_mb: int = DEFAULT_MEMORY_LIMIT_MB,
    out_dir: Path | None = None,
) -> ScultaEvalResult:
    """Evaluate Sculta-Pipe source in a sandboxed Sculta subprocess (or sculta-server).

    Inputs are passed strictly via stdin (never a shell) into an ephemeral
    working directory with sanitized env vars, CPU/file/memory limits, and a
    wall-clock timeout. Returns generated artifact bytes plus parsed inspect
    and lint JSON.
    """
    source = _validate_pipe_source(pipe_source)
    mesh_ext, want_png, want_svg = _normalize_outputs(outputs)
    if view not in VALID_VIEWS:
        raise ValueError(f"unsupported view {view!r}; choose from {', '.join(sorted(VALID_VIEWS))}")
    if unit not in VALID_UNITS:
        raise ValueError(f"unsupported unit {unit!r}; choose from {', '.join(sorted(VALID_UNITS))}")
    if not isinstance(size, int) or not 64 <= size <= 2048:
        raise ValueError("size must be an integer between 64 and 2048")
    if not 0 < timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT_S:g}]")
    if not isinstance(memory_limit_mb, int) or not 64 <= memory_limit_mb <= 4096:
        raise ValueError("memory_limit_mb must be an integer between 64 and 4096")

    server = _server_url()
    if server is not None:
        return _eval_via_server(
            server,
            source,
            mesh_ext=mesh_ext,
            want_png=want_png,
            want_svg=want_svg,
            strict=strict,
            critique=critique,
            scene=scene,
            view=view,
            size=size,
            unit=unit,
            timeout=timeout,
            out_dir=out_dir,
        )

    cmd = _resolve_command(memory_limit_mb=memory_limit_mb)
    if cmd is None:
        _, reason = available()
        raise ScultaUnavailableError(reason)

    with tempfile.TemporaryDirectory(prefix="vs-sculta-") as tmp_raw:
        work = Path(tmp_raw)
        argv: list[str] = ["eval", "--json", "--unit", unit]
        argv.append("--strict" if strict else "--no-strict")
        if scene:
            argv.append("--scene")
        if critique:
            argv.append("--critique")
        expected_files: dict[str, Path] = {}
        if mesh_ext is not None:
            mesh_path = work / f"model.{mesh_ext}"
            argv.extend(["--out", str(mesh_path)])
            expected_files[mesh_ext] = mesh_path
        if want_png:
            png_path = work / "preview.png"
            argv.extend(["--render", str(png_path), "--view", view, "--size", str(size)])
            expected_files["png"] = png_path
        if want_svg:
            svg_path = work / "blueprint.svg"
            argv.extend(["--draw", str(svg_path)])
            expected_files["svg"] = svg_path
        # Read Sculta-Pipe strictly from stdin (`-`), never via shell or path interpolation.
        argv.append("-")

        cpu_cap = max(1, math.ceil(timeout))
        full_argv = _sandboxed_argv(
            [*cmd.argv, *argv], cpu_seconds=cpu_cap, memory_limit_mb=memory_limit_mb, uses_node=cmd.uses_node
        )
        proc = subprocess.Popen(
            full_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(work),
            env=_sandbox_env(work),
            shell=False,
            start_new_session=True,
        )
        try:
            stdout, stderr = _communicate_capped(proc, source.encode("utf-8"), timeout=timeout)
        finally:
            _kill_group(proc)

        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        payload = _parse_json_stdout(stdout) if stdout.strip() else {}

        if proc.returncode == 3:
            err_msg = str(payload.get("error") or stderr_text or "strict manifold/watertight check failed")
            raise ScultaStrictError(err_msg, payload=payload)
        if proc.returncode != 0 or not payload.get("ok", False):
            err_msg = str(payload.get("error") or stderr_text or f"sculta exited with status {proc.returncode}")
            raise ScultaError(err_msg)

        output_bytes: dict[str, bytes] = {}
        for ext, path in expected_files.items():
            if not path.is_file():
                raise ScultaError(f"sculta did not produce expected {ext} artifact")
            file_size = path.stat().st_size
            if not 0 < file_size <= MAX_OUTPUT_FILE_BYTES:
                raise ScultaError(f"sculta {ext} artifact size out of bounds ({file_size} bytes)")
            output_bytes[ext] = path.read_bytes()

        output_paths = _write_outputs(output_bytes, out_dir)
        inspect_data, lint_data = _split_inspect_and_lint(payload)
        return ScultaEvalResult(
            ok=True,
            runner=cmd.runner,
            outputs=output_bytes,
            output_paths=output_paths,
            inspect=inspect_data,
            lint=lint_data,
            raw=payload,
        )


def lint(
    pipe_source: str,
    *,
    strict: bool = True,
    unit: str = "m",
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Run Sculta evaluation with zero artifact export and return inspect + lint JSON."""
    result = eval(
        pipe_source,
        outputs=(),
        strict=strict,
        critique=True,
        unit=unit,
        timeout=timeout,
    )
    return {"ok": result.ok, "inspect": result.inspect, "lint": result.lint, "runner": result.runner}
