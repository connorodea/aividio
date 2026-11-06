"""Hermes kanban board as the visible lane lifecycle (spec 4.2). Tasks are left unassigned so the gateway
never dispatches them to a Hermes worker: lanes-mcp runs lanes itself."""

from __future__ import annotations

import json

from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane


class KanbanError(RuntimeError):
    pass


class Kanban:
    def __init__(self, runner: Runner, hermes: str = "hermes", board: str | None = None) -> None:
        self.runner, self.hermes, self.board = runner, hermes, board

    def _run(self, *args: str) -> str:
        argv = [self.hermes, "kanban"]
        if self.board:
            argv += ["--board", self.board]
        r = self.runner.run([*argv, *args], timeout=60)
        if r.code != 0:
            raise KanbanError(f"hermes kanban {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    def ensure(self, lane: Lane) -> str:
        out = self._run(
            "create",
            lane.id,
            "--body",
            f"{lane.goal}\nlane: {lane.id}/lane.yaml · runtime {lane.runtime}",
            "--idempotency-key",
            lane.id,
            "--completion-contract",
            "local-only",
            "--max-runtime",
            str(int(lane.max_runtime_h * 3600)),
            "--max-retries",
            str(max(1, lane.max_retries)),
            "--json",
        )
        return json.loads(out)["id"]

    def list(self, status: str | None = None) -> list[dict]:
        args = ["list", "--json"] + (["--status", status] if status else [])
        return json.loads(self._run(*args) or "[]")

    def get(self, task_id: str) -> dict:
        return json.loads(self._run("show", "--json", task_id))["task"]

    def claim(self, task_id: str, ttl: int = 1800) -> None:
        self._run("claim", "--ttl", str(ttl), task_id)

    def heartbeat(self, task_id: str, note: str) -> None:
        self._run("heartbeat", "--note", note, task_id)

    def comment(self, task_id: str, text: str) -> None:
        self._run("comment", task_id, *text.split(" "))

    def block(self, task_id: str, reason: str, kind: str = "needs_input") -> None:
        self._run("block", "--kind", kind, task_id, *reason.split(" "))

    def unblock(self, task_id: str) -> None:
        self._run("unblock", task_id)

    def complete(self, task_id: str, summary: str) -> None:
        self._run("complete", "--summary", summary, task_id)
