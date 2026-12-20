"""The single door for every external command (ssh, systemctl, hermes). Tests replace it with FakeRunner."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RunResult:
    code: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def run(self, argv: list[str], timeout: float = 60) -> RunResult: ...


class SubprocessRunner:
    def run(self, argv: list[str], timeout: float = 60) -> RunResult:
        try:
            p = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
            )
        except subprocess.TimeoutExpired:
            return RunResult(124, "", f"timeout after {timeout}s")
        return RunResult(p.returncode, p.stdout, p.stderr)
