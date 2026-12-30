"""Tests for thread-safe bounded subprocess execution (`video_studio.proc`).

Verifies:
- Session isolation (`start_new_session=True`, `shell=False`, no fork-time `preexec_fn`).
- Full process-group reaping (`os.killpg(..., SIGKILL)`) on timeout, including spawned grandchildren.
- Strict stdout/stderr byte caps in both abort (`on_overflow="raise"`) and truncate (`on_overflow="truncate"`) modes,
  including a noisy child attempting to emit >16 MiB to stderr without OOM.
- Linux CPU-time capping via `prlimit` and isolated Python `resource.setrlimit` fallback.
- `render._run_with_progress` timeout reaping and bounded stderr enforcement.
- AST and source-level regression check ensuring zero `preexec_fn` occurrences anywhere in `src/video_studio/`.
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import os
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from video_studio import proc, render

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "video_studio"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def test_run_bounded_captures_stdout_stderr_stdin_and_session_isolation(tmp_path):
    script = (
        "import json, os, sys; "
        "data = sys.stdin.read(); "
        "sys.stderr.write('warn-line'); "
        "print(json.dumps({'data': data, 'cwd': os.getcwd(), 'env': os.environ.get('VS_TEST_VAR'), "
        "'is_session_leader': os.getsid(0) == os.getpid()}))"
    )
    res = proc.run_bounded(
        [sys.executable, "-c", script],
        timeout=5.0,
        stdin_data=b"hello-stdin",
        env={**os.environ, "VS_TEST_VAR": "ok-123"},
        cwd=tmp_path,
        text=True,
    )
    assert res.returncode == 0
    payload = json.loads(res.stdout)
    assert payload["data"] == "hello-stdin"
    assert Path(payload["cwd"]).resolve() == tmp_path.resolve()
    assert payload["env"] == "ok-123"
    assert payload["is_session_leader"] is True
    assert res.stderr == "warn-line"


def test_run_bounded_validates_arguments():
    with pytest.raises(ValueError, match="empty"):
        proc.run_bounded([], timeout=1.0)
    with pytest.raises(ValueError, match="positive"):
        proc.run_bounded([sys.executable, "-c", "pass"], timeout=0)
    with pytest.raises(ValueError, match="non-negative"):
        proc.run_bounded([sys.executable, "-c", "pass"], timeout=1.0, max_stderr_bytes=-1)
    with pytest.raises(ValueError, match="on_overflow"):
        proc.run_bounded([sys.executable, "-c", "pass"], timeout=1.0, on_overflow="drop")  # type: ignore[arg-type]


def test_run_bounded_never_passes_preexec_fn_to_popen(monkeypatch):
    seen_kwargs: dict = {}
    real_popen = subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        seen_kwargs.update(kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(proc.subprocess, "Popen", spy_popen)
    res = proc.run_bounded([sys.executable, "-c", "print('ok')"], timeout=5.0, text=True)
    assert res.returncode == 0
    assert res.stdout.strip() == "ok"
    assert seen_kwargs["start_new_session"] is True
    assert seen_kwargs["shell"] is False
    assert "preexec_fn" not in seen_kwargs


def test_run_bounded_reaps_entire_process_group_on_timeout(tmp_path):
    """A timed-out child AND its spawned grandchild must both be killed via killpg."""
    pid_file = tmp_path / "grandchild.pid"
    child_script = (
        "import pathlib, subprocess, sys, time\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(grand.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run_bounded([sys.executable, "-c", child_script], timeout=10.0)
    elapsed = time.monotonic() - started
    assert elapsed < 40

    assert pid_file.exists(), "child did not spawn grandchild before timeout"
    grandchild_pid = int(pid_file.read_text().strip())
    assert _wait_pid_dead(grandchild_pid), f"grandchild PID {grandchild_pid} survived timeout"


def test_run_bounded_times_out_even_if_child_closes_pipes_early():
    """Closing stdout/stderr early must not bypass the wall-clock deadline."""
    script = "import os, time; os.close(1); os.close(2); time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run_bounded([sys.executable, "-c", script], timeout=0.5)
    assert time.monotonic() - started < 20  # the child sleeps for 30 s


def test_noisy_child_over_16mb_stderr_is_bounded_and_terminated_without_oom(tmp_path):
    """Acceptance criterion: a noisy child printing >16 MB to stderr is bounded and killed without OOM."""
    completed_marker = tmp_path / "finished.txt"
    pid_file = tmp_path / "noisy.pid"
    noisy_script = (
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "chunk = b'E' * 65536\n"
        "for _ in range(320):  # 20 MiB (>16 MB)\n"
        "    sys.stderr.buffer.write(chunk)\n"
        "    sys.stderr.buffer.flush()\n"
        f"pathlib.Path({str(completed_marker)!r}).write_text('done')\n"
    )
    started = time.monotonic()
    with pytest.raises(proc.OutputLimitExceeded) as exc_info:
        proc.run_bounded([sys.executable, "-c", noisy_script], timeout=90.0)
    elapsed = time.monotonic() - started

    err = exc_info.value
    assert err.stream == "stderr"
    assert err.limit_bytes == proc.DEFAULT_MAX_STDERR_BYTES
    assert len(err.output) <= proc.DEFAULT_MAX_STDERR_BYTES
    assert not completed_marker.exists(), "noisy child should be killed before writing all 20 MiB"
    assert elapsed < 60
    if pid_file.exists():
        assert _wait_pid_dead(int(pid_file.read_text().strip()))


def test_run_bounded_aborts_on_stdout_overflow():
    noisy_stdout = "import sys\nchunk = b'O' * 32768\nfor _ in range(20):\n    sys.stdout.buffer.write(chunk)\n"
    with pytest.raises(proc.OutputLimitExceeded) as exc_info:
        proc.run_bounded([sys.executable, "-c", noisy_stdout], timeout=5.0, max_stdout_bytes=64 * 1024)
    assert exc_info.value.stream == "stdout"
    assert len(exc_info.value.output) <= 64 * 1024


def test_run_bounded_truncate_mode_caps_memory_without_blocking_child():
    """In truncate mode, a noisy child finishes cleanly while parent memory stays capped."""
    script = (
        "import sys\n"
        "chunk = b'X' * 32768\n"
        "for _ in range(16):  # 512 KiB each\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "    sys.stderr.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.flush()\n"
    )
    res = proc.run_bounded(
        [sys.executable, "-c", script],
        timeout=10.0,
        max_stdout_bytes=16 * 1024,
        max_stderr_bytes=8 * 1024,
        on_overflow="truncate",
    )
    assert res.returncode == 0
    assert len(res.stdout) == 16 * 1024
    assert len(res.stderr) == 8 * 1024


def test_run_bounded_is_safe_under_concurrent_threads():
    def worker(i: int) -> int:
        res = proc.run_bounded([sys.executable, "-c", f"print({i} * 2)"], timeout=20.0, text=True)
        assert res.returncode == 0
        return int(res.stdout.strip())

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(16)))
    assert results == [i * 2 for i in range(16)]


def test_wrap_cpu_limit_uses_prlimit_on_linux_and_clamps_to_hard_limit(monkeypatch):
    monkeypatch.setattr(proc.shutil, "which", lambda name: "/usr/bin/prlimit" if name == "prlimit" else None)
    monkeypatch.setattr(proc.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(proc.resource, "getrlimit", lambda _which: (resource.RLIM_INFINITY, resource.RLIM_INFINITY))

    wrapped = proc.wrap_cpu_limit(["ffmpeg", "-version"], 30, platform="linux")
    assert wrapped == ["/usr/bin/prlimit", "--cpu=120:125", "--", "ffmpeg", "-version"]

    # If the parent already has a stricter hard limit, clamp soft/hard so prlimit never gets EPERM.
    monkeypatch.setattr(proc.resource, "getrlimit", lambda _which: (50, 50))
    clamped = proc.wrap_cpu_limit(["ffmpeg", "-version"], 30, platform="linux")
    assert clamped == ["/usr/bin/prlimit", "--cpu=50:50", "--", "ffmpeg", "-version"]


def test_wrap_cpu_limit_fallback_launcher_enforces_rlimit_cpu(monkeypatch):
    """When prlimit is absent on Linux, the isolated Python launcher applies RLIMIT_CPU before execvp."""
    monkeypatch.setattr(proc.shutil, "which", lambda _name: None)
    monkeypatch.setattr(proc.os, "cpu_count", lambda: 1)

    child_cmd = [
        sys.executable,
        "-c",
        "import json, resource; print(json.dumps(list(resource.getrlimit(resource.RLIMIT_CPU))))",
    ]
    wrapped = proc.wrap_cpu_limit(child_cmd, 7, platform="linux")
    assert wrapped[:3] == [sys.executable, "-I", "-c"]

    # Execute the isolated launcher directly on the current host (works on both macOS and Linux).
    res = proc.run_bounded(wrapped, timeout=5.0, cpu_limit=False, text=True)
    assert res.returncode == 0, res.stderr
    soft, hard = json.loads(res.stdout)
    _, cur_hard = resource.getrlimit(resource.RLIMIT_CPU)
    expected_hard = 12 if cur_hard == resource.RLIM_INFINITY else min(12, cur_hard)
    expected_soft = min(7, expected_hard)
    assert (soft, hard) == (expected_soft, expected_hard)


def test_wrap_cpu_limit_is_noop_on_non_linux():
    cmd = ["ffmpeg", "-version"]
    assert proc.wrap_cpu_limit(cmd, 30, platform="darwin") == cmd


def test_render_run_with_progress_bounds_stderr_and_reaps_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(render, "DEFAULT_MAX_STDERR_BYTES", 32 * 1024)
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        noisy_cmd = [ffmpeg_bin, "-f", "lavfi", "-i", "testsrc=duration=20", "-vf", "showinfo", "-f", "null", "-"]
        hung_cmd = [ffmpeg_bin, "-re", "-f", "lavfi", "-i", "testsrc=duration=30", "-f", "null", "-"]
    else:
        noisy = tmp_path / "fake_ffmpeg_noisy.py"
        noisy.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "chunk = b'E' * 16384\n"
            "for _ in range(32):\n"
            "    sys.stderr.buffer.write(chunk)\n"
            "    sys.stderr.buffer.flush()\n",
            encoding="utf-8",
        )
        noisy.chmod(0o755)
        noisy_cmd = [str(noisy)]
        hung = tmp_path / "fake_ffmpeg_hung.py"
        hung.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
        hung.chmod(0o755)
        hung_cmd = [str(hung)]

    # 1. Noisy stderr aborts cleanly with RenderError.
    with pytest.raises(render.RenderError, match="stderr exceeded"):
        render._run_with_progress(noisy_cmd, timeout=90, total_s=20.0, on_fraction=lambda _f: None)

    # 2. Hung process is reaped on timeout.
    started = time.monotonic()
    with pytest.raises(render.RenderError, match="timed out"):
        render._run_with_progress(hung_cmd, timeout=1, total_s=30.0, on_fraction=lambda _f: None)
    assert time.monotonic() - started < 20  # the child sleeps for 30 s


def test_zero_preexec_fn_occurrences_in_src_video_studio():
    """Regression guard: no module in src/video_studio/ may pass or reference preexec_fn."""
    ast_hits: list[str] = []
    text_hits: list[str] = []

    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        rel = py_file.relative_to(SRC_ROOT.parent.parent)
        for lineno, line in enumerate(source.splitlines(), start=1):
            if "preexec_fn" in line:
                text_hits.append(f"{rel}:{lineno}: {line.strip()}")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "preexec_fn":
                        ast_hits.append(f"{rel}:{node.lineno}")

    assert ast_hits == [], f"Active preexec_fn call sites found: {ast_hits}"
    assert text_hits == [], f"preexec_fn references found in src/video_studio/: {text_hits}"
