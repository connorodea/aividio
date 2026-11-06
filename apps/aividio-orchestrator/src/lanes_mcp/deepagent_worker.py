"""The process a deepagent lane runs (DEC-ORCH-0001), started by `adapters/deepagent.py` in its own venv.

It reads the lane prompt, re-checks the litigation guard, appends the orchestrator hard rules, runs the deep
agent graph on LangGraph thread `--thread-id` (resuming `--resume-thread` first, if given), touches the
heartbeat on every graph step, and writes RESULT.yaml when the graph returns. A crash writes `PARTIAL`
(not done), so the brain sees the error and may relaunch. Exit codes: 0 ok, 1 graph error, 2 refused.

The graph sits behind `GraphRunner`; tests pass a fake. `DeepAgentGraph` imports LangChain only when run.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

import yaml

from lanes_mcp.guards import RULES_TEXT, Refused, check_litigation

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
RESUME_MESSAGE = "Continue the task from where the previous attempt stopped."


@dataclass(frozen=True)
class GraphOutcome:
    summary: str
    cost_usd: float | None = None


@runtime_checkable
class GraphRunner(Protocol):
    def run(
        self,
        *,
        prompt: str,
        thread_id: str,
        resume_thread: str | None,
        checkpoint_db: Path,
        workdir: Path,
        model: str,
        beat,
    ) -> GraphOutcome: ...


class DeepAgentGraph:
    """connorodea/deepagents on a LangGraph SQLite checkpointer, model via OpenRouter. Not run live yet."""

    def run(self, *, prompt, thread_id, resume_thread, checkpoint_db, workdir, model, beat) -> GraphOutcome:
        from deepagents import create_deep_agent
        from langchain_openai import ChatOpenAI
        from langgraph.checkpoint.sqlite import SqliteSaver

        llm = ChatOpenAI(model=model, base_url=OPENROUTER_BASE_URL, api_key=os.environ["OPENROUTER_API_KEY"])
        with SqliteSaver.from_conn_string(str(checkpoint_db)) as saver:
            agent = create_deep_agent(model=llm, checkpointer=saver)
            cfg = {"configurable": {"thread_id": thread_id}}
            message = prompt
            if not agent.get_state(cfg).values and resume_thread:
                prev = agent.get_state({"configurable": {"thread_id": resume_thread}})
                if prev.values:
                    agent.update_state(cfg, prev.values)
                    message = RESUME_MESSAGE
            if agent.get_state(cfg).values and message == prompt:
                message = RESUME_MESSAGE  # same thread restarted: continue it, do not re-send the task
            for _ in agent.stream({"messages": [{"role": "user", "content": message}]}, cfg):
                beat()
            last = agent.get_state(cfg).values["messages"][-1]
        return GraphOutcome(summary=str(getattr(last, "content", last))[:500])


def touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def write_result(path: Path, status: str, summary: str, cost_usd: float | None) -> None:
    data = {"schema": "aividio.lane_result/v1", "status": status, "summary": summary}
    if cost_usd is not None:
        data["cost_usd"] = cost_usd
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False))
    tmp.replace(path)


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="deepagent_worker")
    p.add_argument("--prompt", type=Path, required=True)
    p.add_argument("--workdir", type=Path, required=True)
    p.add_argument("--thread-id", required=True)
    p.add_argument("--resume-thread")
    p.add_argument("--checkpoint-db", type=Path, required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--heartbeat", default="heartbeat")
    p.add_argument("--result", default="RESULT.yaml")
    return p.parse_args(argv)


def main(argv: list[str] | None = None, graph: GraphRunner | None = None) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        prompt = a.prompt.read_text()
        check_litigation(prompt)
    except (OSError, Refused) as e:
        print(f"deepagent_worker refused: {e}", file=sys.stderr)
        return 2
    heartbeat, result = a.workdir / a.heartbeat, a.workdir / a.result
    touch(heartbeat)
    started = time.time()
    try:
        outcome = (graph or DeepAgentGraph()).run(
            prompt=f"{prompt.rstrip()}\n\n{RULES_TEXT}",
            thread_id=a.thread_id,
            resume_thread=a.resume_thread,
            checkpoint_db=a.checkpoint_db,
            workdir=a.workdir,
            model=a.model,
            beat=lambda: touch(heartbeat),
        )
    except Exception as e:  # noqa: BLE001 - any graph failure becomes a PARTIAL result, never a silent exit
        write_result(result, "PARTIAL", f"deepagent error on {a.thread_id}: {e}"[:500], None)
        print(f"deepagent_worker: {e!r}", file=sys.stderr)
        return 1
    # Keep a RESULT.yaml the agent wrote during this run; replace one left by an earlier attempt.
    if not result.exists() or result.stat().st_mtime < started:
        write_result(result, "LIVE", outcome.summary, outcome.cost_usd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
