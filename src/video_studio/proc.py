"""Thread-safe subprocess execution with process-group reaping, bounded pipes, and Linux CPU caps.

Multi-threaded processes (API workers and Celery workers running background daemon threads) must not pass
fork-time callbacks to subprocesses because a fork callback can deadlock on locks held by other threads.
Instead, this module isolates every child in its own session (`start_new_session=True`), reaps the entire
process group via `os.killpg(..., SIGKILL)` on timeout or pipe overflow, drains stdout/stderr with strict
byte caps, and applies Linux CPU-time caps outside the parent process via `prlimit` (with an isolated
Python `resource.setrlimit` launcher fallback when `prlimit` is absent).
"""

from __future__ import annotations

import contextlib
import math
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

DEFAULT_MAX_STDOUT_BYTES = 16 * 1024 * 1024  # 16 MiB (covers 120s mono 44.1 kHz PCM in motion_worker)
DEFAULT_MAX_STDERR_BYTES = 4 * 1024 * 1024  # 4 MiB (bounds noisy stderr without OOM)
_READ_CHUNK_BYTES = 65536
_REAP_GRACE_S = 2.0

# Runs inside a fresh isolated child interpreter when Linux `prlimit` is unavailable, applies RLIMIT_CPU,
# and replaces itself with the target binary. Keeps the parent completely free of fork-time callbacks.
_CPU_LIMIT_LAUNCHER = """
import os, resource, sys
soft, hard = int(sys.argv[1]), int(sys.argv[2])
argv = sys.argv[3:]
try:
    _, cur_hard = resource.getrlimit(resource.RLIMIT_CPU)
    if cur_hard != resource.RLIM_INFINITY:
        hard = min(hard, cur_hard)
        soft = min(soft, hard)
    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
except (OSError, ValueError):
    pass
os.execvp(argv[0], argv)
""".strip()


class OutputLimitExceeded(subprocess.SubprocessError):
    """Raised when a child process exceeds its configured stdout or stderr byte cap."""

    def __init__(self, stream: str, limit_bytes: int, output: bytes = b"") -> None:
        self.stream = stream
        self.limit_bytes = limit_bytes
        self.output = output
        super().__init__(f"subprocess {stream} exceeded {limit_bytes} byte limit")


def cpu_seconds(timeout: float) -> int:
    """CPU-time cap for one media subprocess.

    RLIMIT_CPU counts every thread, so a multi-threaded encode consumes CPU seconds faster than wall time;
    the cap grants the wall timeout across every core.
    """
    return max(1, math.ceil(timeout)) * max(1, os.cpu_count() or 1)


def _clamped_cpu_bounds(cpu: int) -> tuple[int, int]:
    soft = max(1, int(cpu))
    hard = soft + 5
    with contextlib.suppress(OSError, ValueError):
        _, cur_hard = resource.getrlimit(resource.RLIMIT_CPU)
        if cur_hard != resource.RLIM_INFINITY:
            hard = min(hard, cur_hard)
            soft = min(soft, hard)
    return soft, hard


def wrap_cpu_limit(
    cmd: Sequence[str],
    timeout: float | None,
    *,
    cpu_cap_seconds: int | None = None,
    platform: str | None = None,
) -> list[str]:
    """Wrap `cmd` with a Linux CPU-time cap without using any fork-time callback in the parent.

    On Linux, uses `prlimit --cpu=soft:hard -- <cmd>` when available, falling back to an isolated
    `python -I -c` launcher that applies `RLIMIT_CPU` before `os.execvp`. On non-Linux platforms (such as
    macOS), returns `cmd` unchanged because wall-clock timeouts and process-group reaping remain enforced.
    """
    argv = [str(arg) for arg in cmd]
    if not argv:
        raise ValueError("command must not be empty")
    active_platform = sys.platform if platform is None else platform
    if not active_platform.startswith("linux"):
        return argv
    if cpu_cap_seconds is None and timeout is None:
        return argv
    cpu = cpu_cap_seconds if cpu_cap_seconds is not None else cpu_seconds(float(timeout))  # type: ignore[arg-type]
    soft, hard = _clamped_cpu_bounds(cpu)
    prlimit = shutil.which("prlimit")
    if prlimit:
        return [prlimit, f"--cpu={soft}:{hard}", "--", *argv]
    return [sys.executable, "-I", "-c", _CPU_LIMIT_LAUNCHER, str(soft), str(hard), *argv]


def kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """SIGKILL the child's entire process group (started via `start_new_session=True`), leaving no orphans."""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.kill()


def drain_pipe_bounded(
    stream: Any,
    cap: int,
    *,
    on_overflow: Literal["raise", "truncate"],
    proc: subprocess.Popen[Any],
    sink: dict[str, tuple[bytes, bool]],
    key: str,
) -> None:
    """Read a binary pipe up to `cap` bytes.

    In `"raise"` mode, overflowing immediately kills the process group and stops reading.
    In `"truncate"` mode, excess bytes are drained and discarded so the child never stalls on a full pipe
    while parent memory stays strictly bounded at `cap` bytes.
    """
    buf = bytearray()
    overflow = False
    try:
        fd = stream.fileno()
        while True:
            chunk = os.read(fd, _READ_CHUNK_BYTES)
            if not chunk:
                break
            if overflow:
                continue
            if len(buf) + len(chunk) > cap:
                remaining = cap - len(buf)
                if remaining > 0:
                    buf.extend(chunk[:remaining])
                overflow = True
                if on_overflow == "raise":
                    kill_process_group(proc)
                    break
                continue
            buf.extend(chunk)
    except OSError:
        pass
    finally:
        sink[key] = (bytes(buf), overflow)


def run_bounded(
    cmd: Sequence[str],
    *,
    timeout: float,
    cpu_limit: bool = True,
    cpu_cap_seconds: int | None = None,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    on_overflow: Literal["raise", "truncate"] = "raise",
    stdin_data: bytes | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    text: bool = False,
    encoding: str = "utf-8",
    errors: str = "replace",
    on_tick: Callable[[], None] | None = None,
    tick_interval_s: float = 0.25,
) -> subprocess.CompletedProcess[Any]:
    """Run a subprocess safely from any thread with process-group isolation, timeout reaping, and bounded pipes."""
    original_argv = [str(arg) for arg in cmd]
    if not original_argv:
        raise ValueError("command must not be empty")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if max_stdout_bytes < 0 or max_stderr_bytes < 0:
        raise ValueError("pipe byte limits must be non-negative")
    if on_overflow not in ("raise", "truncate"):
        raise ValueError(f"unsupported on_overflow mode: {on_overflow!r}")

    launch_argv = (
        wrap_cpu_limit(original_argv, timeout, cpu_cap_seconds=cpu_cap_seconds) if cpu_limit else original_argv
    )
    proc = subprocess.Popen(
        launch_argv,
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env) if env is not None else None,
        cwd=str(cwd) if cwd is not None else None,
        shell=False,
        start_new_session=True,
    )

    sink: dict[str, tuple[bytes, bool]] = {}
    threads: list[threading.Thread] = []

    def _feed_stdin() -> None:
        assert proc.stdin is not None and stdin_data is not None
        try:
            view = memoryview(stdin_data)
            for offset in range(0, len(view), _READ_CHUNK_BYTES):
                proc.stdin.write(view[offset : offset + _READ_CHUNK_BYTES])
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

    if stdin_data is not None:
        threads.append(threading.Thread(target=_feed_stdin, daemon=True))
    threads.append(
        threading.Thread(
            target=drain_pipe_bounded,
            args=(proc.stdout, max_stdout_bytes),
            kwargs={"on_overflow": on_overflow, "proc": proc, "sink": sink, "key": "stdout"},
            daemon=True,
        )
    )
    threads.append(
        threading.Thread(
            target=drain_pipe_bounded,
            args=(proc.stderr, max_stderr_bytes),
            kwargs={"on_overflow": on_overflow, "proc": proc, "sink": sink, "key": "stderr"},
            daemon=True,
        )
    )

    timed_out = False
    returncode: int | None = None
    try:
        for thread in threads:
            thread.start()

        deadline = time.monotonic() + timeout
        if on_tick is not None:
            on_tick()
        while any(thread.is_alive() for thread in threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                kill_process_group(proc)
                for thread in threads:
                    thread.join(_REAP_GRACE_S)
                break
            if on_tick is None:
                for thread in threads:
                    thread.join(max(0.0, deadline - time.monotonic()))
            else:
                slice_s = min(remaining, max(0.01, tick_interval_s))
                for thread in threads:
                    if thread.is_alive():
                        thread.join(slice_s)
                        break
                if any(thread.is_alive() for thread in threads):
                    on_tick()

        if not timed_out:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process_group(proc)

        if returncode is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                returncode = proc.wait(timeout=_REAP_GRACE_S)
    finally:
        if proc.poll() is None:
            kill_process_group(proc)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=_REAP_GRACE_S)
        for thread in threads:
            if thread.is_alive():
                thread.join(0.5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()

    stdout_bytes, stdout_over = sink.get("stdout", (b"", False))
    stderr_bytes, stderr_over = sink.get("stderr", (b"", False))

    if on_overflow == "raise":
        if stdout_over:
            raise OutputLimitExceeded("stdout", max_stdout_bytes, stdout_bytes)
        if stderr_over:
            raise OutputLimitExceeded("stderr", max_stderr_bytes, stderr_bytes)

    if timed_out:
        out_val: bytes | str = stdout_bytes.decode(encoding, errors=errors) if text else stdout_bytes
        err_val: bytes | str = stderr_bytes.decode(encoding, errors=errors) if text else stderr_bytes
        raise subprocess.TimeoutExpired(cmd=original_argv, timeout=timeout, output=out_val, stderr=err_val)

    final_rc = returncode if returncode is not None else (proc.returncode if proc.returncode is not None else -1)
    if text:
        return subprocess.CompletedProcess(
            original_argv,
            final_rc,
            stdout_bytes.decode(encoding, errors=errors),
            stderr_bytes.decode(encoding, errors=errors),
        )
    return subprocess.CompletedProcess(original_argv, final_rc, stdout_bytes, stderr_bytes)
