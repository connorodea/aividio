"""vps runtime (spec 4.4): a lane is a transient systemd unit, started over ssh, or locally when the
orchestrator runs on the same host (ssh target "local")."""

from __future__ import annotations

import shlex
import time

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane


class VpsAdapter:
    def __init__(self, runner: Runner, ssh_targets: dict[str, str], scope: str = "user") -> None:
        self.runner, self.ssh_targets, self.scope = runner, ssh_targets, scope

    def _argv(self, host: str | None, remote: list[str]) -> list[str]:
        target = self.ssh_targets.get(host or "local", host or "local")
        if target == "local":
            return remote
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, shlex.join(remote)]

    def _scope(self) -> list[str]:
        return ["--user"] if self.scope == "user" else []

    def start(self, lane: Lane, attempt: int) -> Handle:
        unit = f"lane-{lane.id}-{attempt}"
        remote = [
            "systemd-run",
            *self._scope(),
            "--unit",
            unit,
            "--collect",
            f"--property=RuntimeMaxSec={int(lane.max_runtime_h * 3600)}",
            f"--working-directory={lane.workdir}",
            "bash",
            "-lc",
            lane.command or "",
        ]
        r = self.runner.run(self._argv(lane.host, remote), timeout=60)
        if r.code != 0:
            raise AdapterError(f"start {unit} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return Handle("vps", lane.host, unit, attempt, time.time())

    def alive(self, handle: Handle) -> bool:
        r = self.runner.run(self._argv(handle.host, ["systemctl", *self._scope(), "is-active", handle.ref]))
        return r.stdout.strip() in {"active", "activating"}

    def logs(self, handle: Handle, n: int = 20) -> str:
        cmd = ["journalctl", *self._scope(), "-u", handle.ref, "-n", str(n), "--no-pager", "-o", "cat"]
        return self.runner.run(self._argv(handle.host, cmd)).stdout

    def stop(self, handle: Handle) -> None:
        self.runner.run(self._argv(handle.host, ["systemctl", *self._scope(), "stop", handle.ref]))

    def read(self, lane: Lane, relpath: str) -> str | None:
        r = self.runner.run(self._argv(lane.host, ["cat", "--", f"{lane.workdir}/{relpath}"]))
        return r.stdout if r.code == 0 else None

    def mtime(self, lane: Lane, relpath: str) -> float | None:
        r = self.runner.run(self._argv(lane.host, ["stat", "-c", "%Y", "--", f"{lane.workdir}/{relpath}"]))
        try:
            return float(r.stdout.strip()) if r.code == 0 else None
        except ValueError:
            return None
