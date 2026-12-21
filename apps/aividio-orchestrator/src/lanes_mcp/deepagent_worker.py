"""The process a deepagent lane runs (DEC-ORCH-0001), started by `adapters/deepagent.py` in its own venv.

It reads the lane prompt, re-checks the litigation guard, appends the orchestrator hard rules, runs the deep
agent graph on LangGraph thread `--thread-id` (resuming `--resume-thread` first, if given), touches the
heartbeat on every graph step, and writes RESULT.yaml when the graph returns. A crash writes `PARTIAL`
(not done), so the brain sees the error and may relaunch. Exit codes: 0 ok, 1 graph error, 2 refused.

The agent gets file tools sandboxed to the lane workdir (no shell) and, with `--lanes-mcp`, the read-only
lanes-mcp tools. Cost is OpenRouter's per-call `usage.cost`, summed over the calls this attempt made.

The graph sits behind `GraphRunner`; tests pass a fake. `DeepAgentGraph` imports LangChain only when run.
"""

from __future__ import annotations

import argparse
import asyncio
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
# A lane may look at lanes; it may never launch, relaunch or create one (the brain's job, behind approval).
LANE_TOOLS = frozenset({"lane_list", "lane_status", "lane_result", "budget_check"})
LANES_MCP_ENV = ("LANES_MCP_CONFIG", "HERMES_HOME", "PATH", "HOME")


def lanes_mcp_connection(command: str) -> dict:
    """langchain-mcp-adapters stdio connection to lanes-mcp. Only its config env passes, not the model key."""
    env = {k: os.environ[k] for k in LANES_MCP_ENV if k in os.environ}
    return {"lanes": {"transport": "stdio", "command": command, "args": [], "env": env}}


def attempt_cost(messages: list, start: int) -> float | None:
    """Sum OpenRouter `usage.cost` over messages[start:]; None when none of them reported a cost."""
    costs = [
        c
        for m in messages[start:]
        if (c := (getattr(m, "response_metadata", None) or {}).get("token_usage", {}).get("cost")) is not None
    ]
    return float(sum(costs)) if costs else None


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
    """connorodea/deepagents on a LangGraph SQLite checkpointer, model via OpenRouter.

    `llm` and `tools` replace the OpenRouter model and the lanes-mcp tools (offline tests pass fakes).
    """

    def __init__(self, lanes_mcp: str | None = None, llm=None, tools: list | None = None) -> None:
        self.lanes_mcp = lanes_mcp
        self.llm = llm
        self.tools = tools

    def run(self, *, prompt, thread_id, resume_thread, checkpoint_db, workdir, model, beat) -> GraphOutcome:
        # MCP tools are async-only, so the whole graph runs async.
        return asyncio.run(
            self._run(prompt, thread_id, resume_thread, Path(checkpoint_db), Path(workdir), model, beat)
        )

    async def _lane_tools(self) -> list:
        if self.tools is not None:
            return self.tools
        if not self.lanes_mcp:
            return []
        from langchain_mcp_adapters.client import MultiServerMCPClient

        tools = await MultiServerMCPClient(lanes_mcp_connection(self.lanes_mcp)).get_tools()
        return [t for t in tools if t.name in LANE_TOOLS]

    def _model(self, model: str):
        if self.llm is not None:
            return self.llm
        from langchain_openai import ChatOpenAI

        # No streaming: OpenRouter's usage.cost reaches response_metadata only on a full response.
        return ChatOpenAI(
            model=model,
            base_url=OPENROUTER_BASE_URL,
            api_key=os.environ["OPENROUTER_API_KEY"],
            extra_body={"usage": {"include": True}},
            disable_streaming=True,
        )

    async def _run(
        self, prompt, thread_id, resume_thread, checkpoint_db, workdir, model, beat
    ) -> GraphOutcome:
        from deepagents import create_deep_agent
        from deepagents.backends import FilesystemBackend
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
        tools = await self._lane_tools()
        async with AsyncSqliteSaver.from_conn_string(str(checkpoint_db)) as saver:
            agent = create_deep_agent(
                model=self._model(model),
                tools=tools,
                # virtual_mode: file tools see only the lane workdir; `..` and outside paths fail.
                backend=FilesystemBackend(root_dir=workdir, virtual_mode=True),
                checkpointer=saver,
            )
            cfg = {"configurable": {"thread_id": thread_id}}
            message = prompt
            if not (await agent.aget_state(cfg)).values and resume_thread:
                prev = await agent.aget_state({"configurable": {"thread_id": resume_thread}})
                if prev.values:
                    await agent.aupdate_state(cfg, prev.values)
                    message = RESUME_MESSAGE
            state = (await agent.aget_state(cfg)).values
            if state and message == prompt:
                message = RESUME_MESSAGE  # same thread restarted: continue it, do not re-send the task
            start = len(state.get("messages", [])) if state else 0
            async for _ in agent.astream({"messages": [{"role": "user", "content": message}]}, cfg):
                beat()
            messages = (await agent.aget_state(cfg)).values["messages"]
        last = messages[-1]
        return GraphOutcome(
            summary=str(getattr(last, "content", last))[:500], cost_usd=attempt_cost(messages, start)
        )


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
    p.add_argument("--lanes-mcp", help="lanes-mcp binary; gives the agent the read-only lane tools")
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
        outcome = (graph or DeepAgentGraph(lanes_mcp=a.lanes_mcp)).run(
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
