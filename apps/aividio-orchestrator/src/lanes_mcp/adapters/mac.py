"""mac runtime (spec 4.4, 8): a lane is `claude -p` under nohup on the Mac, reached over ssh.

Liveness is the pid plus the lane's heartbeat file mtime (see `mtime`). If the Mac is unreachable,
`start` raises "mac unreachable" so the caller keeps the lane blocked instead of moving it elsewhere.
The prompt is read from the orchestrator-side lane dir (`lanes_root/<id>/prompt_file`).
"""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.runner import Runner, RunResult
from lanes_mcp.schemas import Lane

# Never leak the orchestrator's own credentials into a worker it starts.
SCRUBBED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "GITHUB_TOKEN")


class MacAdapter:
    def __init__(
        self, runner: Runner, ssh_targets: dict[str, str], lanes_root: Path | str | None = None
    ) -> None:
        self.runner, self.ssh_targets = runner, ssh_targets
        self.lanes_root = Path(lanes_root) if lanes_root is not None else None

    def _target(self) -> str:
        return self.ssh_targets.get("mac", "mac")

    def _ssh(self, command: str, timeout: float = 60) -> RunResult:
        target = self._target()
        if target == "local":
            return self.runner.run(["bash", "-lc", command], timeout=timeout)
        return self.runner.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, command],
            timeout=timeout,
        )

    def _prompt(self, lane: Lane) -> str:
        if not lane.prompt_file:
            raise AdapterError(f"mac lane {lane.id} needs prompt_file")
        if self.lanes_root is None:
            raise AdapterError("mac adapter needs lanes_root to read prompt_file")
        path = self.lanes_root / lane.id / lane.prompt_file
        try:
            return path.read_text()
        except OSError as e:
            raise AdapterError(f"mac lane {lane.id}: cannot read prompt {path}: {e}") from e

    def _log_path(self, lane: Lane, attempt: int) -> str:
        return f"{lane.workdir.rstrip('/')}/.lanes/{lane.id}-{attempt}.log"

    def start(self, lane: Lane, attempt: int) -> Handle:
        log = self._log_path(lane, attempt)
        log_dir = str(Path(log).parent)
        claude = f"claude -p {shlex.quote(self._prompt(lane))}"
        if lane.model:
            claude += f" --model {shlex.quote(lane.model)}"
        inner = (
            f"mkdir -p {shlex.quote(log_dir)} && cd {shlex.quote(lane.workdir)} "
            f"&& unset {' '.join(SCRUBBED_ENV)} && exec {claude}"
        )
        command = f"nohup bash -c {shlex.quote(inner)} > {shlex.quote(log)} 2>&1 < /dev/null & echo $!"
        r = self._ssh(command)
        if r.code == 255:
            raise AdapterError(f"mac unreachable: {(r.stderr or r.stdout).strip()[:300]}")
        if r.code != 0:
            raise AdapterError(f"start mac lane {lane.id} failed: {(r.stderr or r.stdout).strip()[:300]}")
        pid = r.stdout.strip().splitlines()[0].strip() if r.stdout.strip() else ""
        if not pid.isdigit():
            raise AdapterError(f"start mac lane {lane.id}: no pid in reply {r.stdout.strip()[:100]!r}")
        return Handle("mac", self._target(), pid, attempt, time.time(), log)

    def alive(self, handle: Handle) -> bool:
        if not handle.ref.isdigit():
            return False
        r = self._ssh(f"kill -0 {handle.ref}", timeout=15)
        # ssh's own failure is 255: an unreachable Mac is unknown, not dead, so relaunch must not proceed.
        if r.code == 255:
            raise AdapterError(f"mac unreachable: {(r.stderr or r.stdout).strip()[:300]}")
        return r.code == 0

    def logs(self, handle: Handle, n: int = 20) -> str:
        if not handle.log_path:
            return ""
        r = self._ssh(f"tail -n {int(n)} {shlex.quote(handle.log_path)}", timeout=15)
        return r.stdout if r.code == 0 else ""

    def stop(self, handle: Handle) -> None:
        if handle.ref.isdigit():
            self._ssh(f"kill -TERM {handle.ref}", timeout=15)

    def read(self, lane: Lane, relpath: str) -> str | None:
        r = self._ssh(f"cat {shlex.quote(f'{lane.workdir}/{relpath}')}", timeout=15)
        return r.stdout if r.code == 0 else None

    def mtime(self, lane: Lane, relpath: str) -> float | None:
        r = self._ssh(f"stat -f %m {shlex.quote(f'{lane.workdir}/{relpath}')}", timeout=15)
        try:
            return float(r.stdout.strip()) if r.code == 0 else None
        except ValueError:
            return None
