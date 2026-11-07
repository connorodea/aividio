"""deepagent runtime (DEC-ORCH-0001, phase 3b): a lane is a LangChain deep agent run by `deepagent_worker`.

The worker runs in its own venv (`deepagent_python`, pinned in deploy/deepagent/requirements.txt), so
lanes-mcp never imports LangChain. The adapter starts it under nohup and returns the worker pid; liveness is
that pid plus the heartbeat the worker touches on every graph step. Each attempt is LangGraph thread
`<lane>-<attempt>`; attempt N > 1 passes `--resume-thread <lane>-<N-1>` so a relaunch continues from the
previous attempt's last checkpoint instead of starting over.
"""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"  # the brain's model (PLAN-DEVIATIONS phase 2 #5)


class DeepagentAdapter:
    def __init__(
        self,
        runner: Runner,
        lanes_root: Path | str,
        python: str | None,
        checkpoint_db: Path | str | None = None,
        lanes_mcp: str | None = None,
    ) -> None:
        self.runner = runner
        self.lanes_root = Path(lanes_root)
        self.python = python
        self.checkpoint_db = Path(checkpoint_db) if checkpoint_db else self.lanes_root / "deepagent.sqlite"
        self.lanes_mcp = lanes_mcp

    def _command(self, lane: Lane, attempt: int) -> tuple[list[str], Path]:
        if not self.python:
            raise AdapterError("deepagent adapter needs deepagent_python in orchestrator.yaml")
        prompt = self.lanes_root / lane.id / (lane.prompt_file or "")
        if not lane.prompt_file or not prompt.is_file():
            raise AdapterError(f"deepagent lane {lane.id}: cannot read prompt {prompt}")
        workdir = Path(lane.workdir)
        argv = [
            self.python, "-m", "lanes_mcp.deepagent_worker",
            "--prompt", str(prompt),
            "--workdir", str(workdir),
            "--thread-id", f"{lane.id}-{attempt}",
            "--checkpoint-db", str(self.checkpoint_db),
            "--model", lane.model or DEFAULT_MODEL,
            "--heartbeat", lane.heartbeat_file,
            "--result", lane.result_file,
        ]  # fmt: skip
        if attempt > 1:
            argv += ["--resume-thread", f"{lane.id}-{attempt - 1}"]
        if self.lanes_mcp:
            argv += ["--lanes-mcp", self.lanes_mcp]
        return argv, workdir / ".lanes" / f"{lane.id}-{attempt}.log"

    def start(self, lane: Lane, attempt: int) -> Handle:
        argv, log = self._command(lane, attempt)
        inner = (
            f"mkdir -p {shlex.quote(str(log.parent))} && cd {shlex.quote(lane.workdir)} "
            f"&& exec {shlex.join(argv)}"
        )
        outer = f"nohup bash -c {shlex.quote(inner)} > {shlex.quote(str(log))} 2>&1 < /dev/null & echo $!"
        r = self.runner.run(["bash", "-lc", outer], timeout=60)
        if r.code != 0:
            raise AdapterError(
                f"start deepagent lane {lane.id} failed: {(r.stderr or r.stdout).strip()[:300]}"
            )
        pid = r.stdout.strip().splitlines()[0].strip() if r.stdout.strip() else ""
        if not pid.isdigit():
            raise AdapterError(f"start deepagent lane {lane.id}: no pid in reply {r.stdout.strip()[:100]!r}")
        return Handle("deepagent", None, pid, attempt, time.time(), str(log))

    def alive(self, handle: Handle) -> bool:
        if not handle.ref.isdigit():
            return False
        return self.runner.run(["kill", "-0", handle.ref], timeout=15).code == 0

    def logs(self, handle: Handle, n: int = 20) -> str:
        if not handle.log_path:
            return ""
        r = self.runner.run(["tail", "-n", str(int(n)), handle.log_path], timeout=15)
        return r.stdout if r.code == 0 else ""

    def stop(self, handle: Handle) -> None:
        if handle.ref.isdigit():
            self.runner.run(["kill", "-TERM", handle.ref], timeout=15)

    def read(self, lane: Lane, relpath: str) -> str | None:
        try:
            return (Path(lane.workdir) / relpath).read_text()
        except OSError:
            return None

    def mtime(self, lane: Lane, relpath: str) -> float | None:
        try:
            return (Path(lane.workdir) / relpath).stat().st_mtime
        except OSError:
            return None
