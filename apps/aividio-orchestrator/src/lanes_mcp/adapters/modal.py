"""modal runtime (spec 4.4): a lane is a `fanout run` or `modal run` client, supervised locally.

`fanout run` blocks until the Modal pool finishes, so the adapter starts it under nohup and returns the
client pid; liveness is that pid while results stream to
`workdir/.lanes/<lane>-<attempt>.results.jsonl`. `MODAL_PROFILE=connorodea` is set by the adapter for every
launch, and a lane command that tries to set it is refused. Only `fanout run` and `modal run` are accepted,
so a lane can never deploy or touch Modal secrets through this adapter.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from pathlib import Path

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.guards import check_litigation
from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane

RUN_SUBCOMMANDS = {"fanout": "run", "modal": "run"}
FANOUT_VALUE_OPTIONS = {"--out", "--concurrency"}  # `fanout run --help`: options that take a value
PROFILE_ASSIGNMENT = re.compile(r"\bMODAL_PROFILE\b")


class ModalAdapter:
    def __init__(
        self, runner: Runner, lanes_root: Path | str | None = None, profile: str = "connorodea"
    ) -> None:
        self.runner = runner
        self.lanes_root = Path(lanes_root) if lanes_root is not None else None
        self.profile = profile

    def _paths(self, lane: Lane, attempt: int) -> tuple[Path, Path, Path]:
        base = Path(lane.workdir) / ".lanes"
        return (
            base / f"{lane.id}-{attempt}.log",
            base / f"{lane.id}-{attempt}.results.jsonl",
            base / f"{lane.id}-{attempt}.manifest.jsonl",
        )

    def _prompt_manifest(self, lane: Lane, manifest: Path) -> None:
        if self.lanes_root is None:
            raise AdapterError("modal adapter needs lanes_root to read prompt_file")
        prompt_path = self.lanes_root / lane.id / lane.prompt_file
        try:
            prompt = prompt_path.read_text()
        except OSError as e:
            raise AdapterError(f"modal lane {lane.id}: cannot read prompt {prompt_path}: {e}") from e
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"id": lane.id, "prompt": prompt}) + "\n")

    def _manifest_path(self, lane: Lane, argv: list[str]) -> Path:
        args, positional = iter(argv[2:]), None
        for a in args:
            if a in FANOUT_VALUE_OPTIONS:
                next(args, None)
            elif not a.startswith("-"):
                positional = a
                break
        if positional is None:
            raise AdapterError("fanout run needs a manifest path")
        path = Path(positional)
        if not path.is_absolute():
            path = Path(lane.workdir) / path
        if not path.is_file():
            raise AdapterError(f"fanout manifest not found: {path}")
        try:
            check_litigation(path.read_text())
        except OSError as e:
            raise AdapterError(f"fanout manifest not readable: {path}: {e}") from e
        return path

    def _command(self, lane: Lane, attempt: int) -> tuple[list[str], Path]:
        log, results, manifest = self._paths(lane, attempt)
        if lane.command and PROFILE_ASSIGNMENT.search(lane.command):
            raise AdapterError("modal adapter sets MODAL_PROFILE=connorodea; lane command must not set it")
        if lane.command:
            argv = shlex.split(lane.command)
        elif lane.prompt_file:
            self._prompt_manifest(lane, manifest)
            argv = ["fanout", "run", str(manifest)]
        else:
            raise AdapterError(f"modal lane {lane.id} needs command or prompt_file")
        if len(argv) < 2 or argv[0] not in RUN_SUBCOMMANDS or argv[1] != RUN_SUBCOMMANDS[argv[0]]:
            raise AdapterError(
                f"modal adapter only starts `fanout run` or `modal run`, got {lane.command or ''!r}"
            )
        if argv[0] == "fanout":
            self._manifest_path(lane, argv)
            if not any(a == "--out" or a.startswith("--out=") for a in argv):
                argv += ["--out", str(results)]
        return argv, log

    def start(self, lane: Lane, attempt: int) -> Handle:
        argv, log = self._command(lane, attempt)
        inner = (
            f"mkdir -p {shlex.quote(str(log.parent))} && cd {shlex.quote(lane.workdir)} "
            f"&& export MODAL_PROFILE={shlex.quote(self.profile)} && exec {shlex.join(argv)}"
        )
        outer = f"nohup bash -c {shlex.quote(inner)} > {shlex.quote(str(log))} 2>&1 < /dev/null & echo $!"
        r = self.runner.run(["bash", "-lc", outer], timeout=60)
        if r.code != 0:
            raise AdapterError(f"start modal lane {lane.id} failed: {(r.stderr or r.stdout).strip()[:300]}")
        pid = r.stdout.strip().splitlines()[0].strip() if r.stdout.strip() else ""
        if not pid.isdigit():
            raise AdapterError(f"start modal lane {lane.id}: no pid in reply {r.stdout.strip()[:100]!r}")
        return Handle("modal", None, pid, attempt, time.time(), str(log))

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
