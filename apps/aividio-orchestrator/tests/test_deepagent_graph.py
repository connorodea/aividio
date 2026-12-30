"""ORCH-020: the real DeepAgentGraph (deepagents + LangGraph checkpointer), scripted fake model, offline.

Needs the deepagent venv (deploy/deepagent/requirements.txt + pytest); skipped in the lanes-mcp venv.
"""

import asyncio
import os
from pathlib import Path

import pytest

pytest.importorskip("deepagents")

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from lanes_mcp.deepagent_worker import LANE_TOOLS, DeepAgentGraph  # noqa: E402


class ScriptedModel(BaseChatModel):
    """Replies from a script; an Exception in the script is raised (a killed attempt). Records what it saw."""

    script: list
    seen: list = []
    bound: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.bound[:] = [getattr(t, "name", None) or t.get("name") for t in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(list(messages))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        text, calls, cost = step
        msg = AIMessage(
            content=text,
            tool_calls=[{"name": n, "args": a, "id": f"c{len(self.seen)}"} for n, a in calls],
            response_metadata={"token_usage": {"cost": cost}},
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


def run(graph, tmp_path, thread, resume=None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    beats = []
    out = graph.run(
        prompt="write notes.md",
        thread_id=thread,
        resume_thread=resume,
        checkpoint_db=tmp_path / "cp" / "deepagent.sqlite",
        workdir=work,
        model="unused",
        beat=lambda: beats.append(1),
    )
    return out, work, beats


def test_real_graph_writes_in_sandbox_and_sums_cost(tmp_path):
    m = ScriptedModel(
        script=[("", [("write_file", {"file_path": "/notes.md", "content": "hi"})], 0.01), ("done", [], 0.02)]
    )
    out, work, beats = run(DeepAgentGraph(llm=m, tools=[]), tmp_path, "lane-1")
    assert (work / "notes.md").read_text().strip() == "hi"
    assert out.summary == "done" and out.cost_usd == pytest.approx(0.03)
    assert beats
    assert "write_file" in m.bound and "execute" not in m.bound  # file tools only, no shell


def test_real_graph_refuses_path_outside_workdir(tmp_path):
    m = ScriptedModel(
        script=[("", [("write_file", {"file_path": "/../escape.md", "content": "x"})], 0.0), ("ok", [], 0.0)]
    )
    run(DeepAgentGraph(llm=m, tools=[]), tmp_path, "lane-1")
    assert not (tmp_path / "escape.md").exists()
    tool_replies = [x for x in m.seen[-1] if isinstance(x, ToolMessage)]
    assert tool_replies and "not allowed" in tool_replies[0].content
    assert not list(tmp_path.glob("**/escape.md"))


def test_killed_attempt_resumes_from_checkpoint(tmp_path):
    first = ScriptedModel(
        script=[
            ("", [("write_file", {"file_path": "/notes.md", "content": "hi"})], 0.5),
            RuntimeError("killed"),
        ]
    )
    with pytest.raises(RuntimeError, match="killed"):
        run(DeepAgentGraph(llm=first, tools=[]), tmp_path, "lane-1")
    second = ScriptedModel(script=[("finished", [], 0.04)], seen=[])
    out, work, _ = run(DeepAgentGraph(llm=second, tools=[]), tmp_path, "lane-2", resume="lane-1")
    history = second.seen[0]
    assert any(isinstance(x, ToolMessage) for x in history)  # attempt 1's write_file step came back
    assert history[-1].content == "Continue the task from where the previous attempt stopped."
    assert (work / "notes.md").exists()
    assert out.summary == "finished" and out.cost_usd == pytest.approx(0.04)  # attempt 1's 0.5 not re-billed


def test_lanes_mcp_tools_over_stdio_are_filtered_to_read_only(tmp_path, monkeypatch):
    # lanes-mcp runs from its own venv (mcp 2.x); the deepagent venv's mcp is the adapters' 1.x client.
    server_python = os.environ.get("LANES_MCP_PYTHON")
    if not server_python:
        pytest.skip("set LANES_MCP_PYTHON to the lanes-mcp venv python")
    src = Path(__file__).resolve().parents[1] / "src"
    cfg = tmp_path / "orchestrator.yaml"
    cfg.write_text(f"lanes_root: {tmp_path / 'lanes'}\nstate_db: {tmp_path / 'state.db'}\n")
    (tmp_path / "lanes").mkdir()
    exe = tmp_path / "lanes-mcp"
    exe.write_text(
        f"#!/bin/sh\nPYTHONPATH={src} exec {server_python} -c 'from lanes_mcp.server import main; main()'\n"
    )
    exe.chmod(0o755)
    monkeypatch.setenv("LANES_MCP_CONFIG", str(cfg))
    names = {t.name for t in asyncio.run(DeepAgentGraph(lanes_mcp=str(exe))._lane_tools())}
    assert names == LANE_TOOLS
    assert os.environ["LANES_MCP_CONFIG"] == str(cfg)
