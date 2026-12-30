from __future__ import annotations

from lanes_mcp.runner import RunResult


class FakeRunner:
    """Records every argv. Replies come from rules: (substring of the joined argv, RunResult).

    First match wins.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rules: list[tuple[str, RunResult]] = []

    def on(self, needle: str, code: int = 0, stdout: str = "", stderr: str = "") -> FakeRunner:
        self.rules.insert(0, (needle, RunResult(code, stdout, stderr)))
        return self

    def run(self, argv: list[str], timeout: float = 60) -> RunResult:
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for needle, result in self.rules:
            if needle in joined:
                return result
        return RunResult(0, "", "")

    def joined(self) -> list[str]:
        return [" ".join(c) for c in self.calls]
