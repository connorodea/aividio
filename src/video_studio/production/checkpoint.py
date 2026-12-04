"""Atomic local checkpoints. Explicit retries avoid replaying an uncertain request after a crash."""

import json
import os
import tempfile
from collections.abc import Callable
from contextvars import Context
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from video_studio.director.llm import Director

from .styles import fingerprint


class ProductionState(TypedDict):
    approved: dict[str, object]


def read_input(path: Path):
    with path.open("rb") as handle:
        raw = handle.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ValueError(f"Input exceeds 512 KiB: {path.name}")
    return json.loads(raw)


def write_text(path: Path, content: str):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            name.unlink(missing_ok=True)
            raise
    try:
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        name.unlink(missing_ok=True)


def dump(path: Path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def now():
    return datetime.now(UTC).isoformat()


def lock_run(handle):
    """The open file owns the lock and releases it automatically on process exit."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def execute(
    run_dir: Path,
    identity: str,
    actions: dict[str, Callable],
    director: Director,
    retry=None,
    feedback="",
    finalize=None,
    accounting=None,
):
    if run_dir.is_symlink():
        raise ValueError("Choose a run directory that is not a symbolic link")
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = run_dir / ".lock"
    if lock_path.is_symlink():
        raise ValueError("Invalid run lock link")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(lock_path, flags, 0o600), "r+") as lock:
        lock_run(lock)
        path = run_dir / "checkpoint.json"
        if path.is_symlink():
            raise ValueError("Invalid checkpoint link")
        if not path.exists() and any(p.name != ".lock" for p in run_dir.iterdir()):
            raise ValueError("Run has files but no checkpoint. Use a new directory or restore its checkpoint.")
        state = (
            json.loads(path.read_bytes())
            if path.exists()
            else {"input_sha256": identity, "stages": {}, "created_at": now()}
        )
        if state["input_sha256"] != identity:
            raise ValueError("Run inputs changed. Use a new directory.")
        records = state["stages"]
        if list(records) != list(actions)[: len(records)]:
            raise ValueError("Checkpoint stages are out of order")
        for index, (name, row) in enumerate(records.items()):
            if row["status"] == "complete":
                if fingerprint(row["artifact"]) != row["sha256"]:
                    raise ValueError(f"Damaged checkpoint at {name}")
            elif row["status"] not in ("failed", "running") or index < len(records) - 1:
                raise ValueError(f"Invalid checkpoint state at {name}")
        if retry and (retry not in records or records[retry]["status"] == "complete"):
            raise ValueError(f"{retry} has no incomplete attempt to retry")
        if accounting:
            accounting.check_history(records)
            if not accounting.summary()["accounting_complete"]:
                raise ValueError("Resolve the outstanding OpenRouter charge before sending another request")

        def run_stage(name: str, action: Callable, stage_state: ProductionState) -> ProductionState:
            approved = stage_state["approved"]
            row = records.get(name, {})
            if row.get("status") == "complete":
                artifact = row["artifact"]
            else:
                if row and retry != name:
                    raise ValueError(
                        f"{name} has an incomplete attempt. Inspect checkpoint and use --retry-stage {name}."
                    )
                attempts = row.get("attempts", [])
                if len(attempts) >= 3:
                    raise ValueError(f"{name} exhausted three attempts. Inspect this run before starting another.")
                attempt = {"started_at": now(), "editor_feedback": feedback if retry == name else ""}
                if accounting:
                    attempt["dispatch_id"] = None

                    def mark_dispatch(request_id, current_attempt=attempt):
                        current_attempt["dispatch_id"] = request_id
                        dump(path, state)

                    accounting.mark_dispatch = mark_dispatch
                attempts.append(attempt)
                records[name] = {"status": "running", "attempts": attempts}
                dump(path, state)
                mark = len(director.budget.usage)
                try:
                    artifact = action(approved)
                except Exception as exc:
                    attempt.update(error=str(exc), ended_at=now(), usage=director.budget.report()[mark:])
                    records[name]["status"] = "failed"
                    dump(path, state)
                    hint = (
                        f"Inspect the checkpoint, then use --retry-stage {name}."
                        if len(attempts) < 3
                        else "Three attempts exhausted. Inspect the checkpoint before starting a new run."
                    )
                    raise ValueError(f"{name} failed: {exc}. {hint}") from exc
                finally:
                    if accounting:
                        accounting.mark_dispatch = None
                attempt.update(ended_at=now(), usage=director.budget.report()[mark:])
                records[name].update(status="complete", artifact=artifact, sha256=fingerprint(artifact))
                dump(path, state)
            dump(run_dir / (name + ".json"), artifact)
            return {"approved": {**approved, name: artifact}}

        graph = StateGraph(ProductionState)
        previous = START
        for name, action in actions.items():
            graph.add_node(name, partial(run_stage, name, action))
            graph.add_edge(previous, name)
            previous = name
        graph.add_edge(previous, END)

        def invoke_graph() -> dict[str, object]:
            with tracing_context(enabled=False):
                return graph.compile().invoke({"approved": {}})["approved"]

        # An embedding Runnable can supply callbacks even when LangSmith is disabled.
        approved = Context().run(invoke_graph)
        if finalize:
            finalize(approved)
        return approved
