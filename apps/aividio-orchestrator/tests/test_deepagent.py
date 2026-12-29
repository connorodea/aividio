import os
import sys

import pytest
import yaml
from pydantic import ValidationError

from lanes_mcp import deepagent_worker as worker
from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.adapters.deepagent import DEFAULT_MODEL, DeepagentAdapter
from lanes_mcp.guards import RULES_TEXT
from lanes_mcp.schemas import Lane, parse_result
from tests.fakes import FakeRunner

PY = "/opt/deepagent-venv/bin/python"
DB = "/srv/lanes/deepagent.sqlite"


def lane(**over):
    data = dict(
        schema="aividio.lane/v1",
        id="research",
        goal="g",
        source="connor",
        approved="2026-11-06",
        runtime="deepagent",
        prompt_file="PROMPT.md",
        workdir="/w",
    )
    data.update(over)
    return Lane.model_validate(data)


@pytest.fixture
def lanes_root(tmp_path):
    d = tmp_path / "lanes" / "research"
    d.mkdir(parents=True)
    (d / "PROMPT.md").write_text("find three trends")
    return tmp_path / "lanes"


@pytest.fixture
def workdir(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    return w


def adapter(r, lanes_root, python=PY):
    return DeepagentAdapter(r, lanes_root, python=python, checkpoint_db=DB)


def worker_argv(cmd: str) -> str:
    """The inner `exec ...` part of the nohup launch line."""
    return cmd.split("exec ", 1)[1]


# --- schema ---


def test_schema_accepts_deepagent_runtime():
    assert lane().runtime == "deepagent"


def test_schema_refuses_deepagent_without_prompt_file():
    with pytest.raises(ValidationError, match="deepagent lane needs prompt_file"):
        lane(prompt_file=None, command="echo hi")


# --- adapter ---


def test_start_launches_worker_with_thread_and_paths(lanes_root, workdir):
    r = FakeRunner().on("nohup bash", stdout="5151\n")
    h = adapter(r, lanes_root).start(lane(workdir=str(workdir)), attempt=1)
    assert h == Handle("deepagent", None, "5151", 1, h.started_at, f"{workdir}/.lanes/research-1.log")
    cmd = r.calls[0][2]
    assert r.calls[0][:2] == ["bash", "-lc"]
    assert cmd.startswith("nohup bash -c ") and cmd.endswith("< /dev/null & echo $!")
    inner = worker_argv(cmd)
    assert f"{PY} -m lanes_mcp.deepagent_worker" in inner
    assert "--thread-id research-1" in inner
    assert f"--checkpoint-db {DB}" in inner
    assert f"--prompt {lanes_root}/research/PROMPT.md" in inner
    assert f"--workdir {workdir}" in inner
    assert f"--model {DEFAULT_MODEL}" in inner
    assert "--resume-thread" not in inner


def test_relaunch_resumes_previous_attempt_thread(lanes_root, workdir):
    r = FakeRunner().on("nohup bash", stdout="77\n")
    adapter(r, lanes_root).start(lane(workdir=str(workdir), model="x/escalate"), attempt=3)
    inner = worker_argv(r.calls[0][2])
    assert "--thread-id research-3" in inner
    assert "--resume-thread research-2" in inner
    assert "--model x/escalate" in inner


def test_start_refuses_without_python(lanes_root, workdir):
    r = FakeRunner()
    with pytest.raises(AdapterError, match="deepagent_python"):
        adapter(r, lanes_root, python=None).start(lane(workdir=str(workdir)), 1)
    assert r.calls == []


def test_start_refuses_missing_prompt(lanes_root, workdir):
    r = FakeRunner()
    with pytest.raises(AdapterError, match="cannot read prompt"):
        adapter(r, lanes_root).start(lane(workdir=str(workdir), prompt_file="NOPE.md"), 1)
    assert r.calls == []


def test_start_raises_on_launch_failure_or_bad_pid(lanes_root, workdir):
    with pytest.raises(AdapterError, match="failed"):
        adapter(FakeRunner().on("nohup", code=1, stderr="boom"), lanes_root).start(
            lane(workdir=str(workdir)), 1
        )
    with pytest.raises(AdapterError, match="no pid"):
        adapter(FakeRunner().on("nohup", stdout="oops"), lanes_root).start(lane(workdir=str(workdir)), 1)


def test_alive_logs_stop(lanes_root):
    h = Handle("deepagent", None, "5151", 1, 0.0, "/w/.lanes/research-1.log")
    r = FakeRunner().on("kill -0 5151", code=0).on("tail", stdout="step 4\n")
    a = adapter(r, lanes_root)
    assert a.alive(h) is True
    assert a.logs(h, 5) == "step 4\n"
    a.stop(h)
    assert ["kill", "-TERM", "5151"] in r.calls
    assert a.alive(Handle("deepagent", None, "x", 1, 0.0)) is False
    assert adapter(FakeRunner().on("kill -0", code=1), lanes_root).alive(h) is False


def test_read_and_mtime(lanes_root, workdir):
    (workdir / "RESULT.yaml").write_text("x")
    a = adapter(FakeRunner(), lanes_root)
    lane_ = lane(workdir=str(workdir))
    assert a.read(lane_, "RESULT.yaml") == "x"
    assert a.read(lane_, "missing") is None
    assert a.mtime(lane_, "RESULT.yaml") == (workdir / "RESULT.yaml").stat().st_mtime
    assert a.mtime(lane_, "missing") is None


# --- worker ---


class FakeGraph:
    def __init__(self, steps=3, summary="done", cost=0.12, error=None, writes_result=None):
        self.steps, self.summary, self.cost, self.error = steps, summary, cost, error
        self.writes_result = writes_result  # text the "agent" writes to RESULT.yaml itself
        self.calls = []

    def run(self, *, prompt, thread_id, resume_thread, checkpoint_db, workdir, model, beat):
        self.calls.append(dict(prompt=prompt, thread_id=thread_id, resume_thread=resume_thread, model=model))
        for _ in range(self.steps):
            beat()
        if self.error:
            raise self.error
        if self.writes_result:
            (workdir / "RESULT.yaml").write_text(self.writes_result)
        return worker.GraphOutcome(summary=self.summary, cost_usd=self.cost)


def run_worker(workdir, prompt_path, graph, *extra):
    argv = [
        "--prompt", str(prompt_path),
        "--workdir", str(workdir),
        "--thread-id", "research-2",
        "--checkpoint-db", str(workdir / "cp.sqlite"),
        "--model", "m/x",
        *extra,
    ]  # fmt: skip
    return worker.main(argv, graph=graph)


def test_worker_runs_graph_and_writes_live_result(lanes_root, workdir, monkeypatch):
    beats = []
    g = FakeGraph(steps=4)
    orig = worker.touch
    monkeypatch.setattr(worker, "touch", lambda p: (beats.append(p), orig(p)))
    code = run_worker(workdir, lanes_root / "research/PROMPT.md", g, "--resume-thread", "research-1")
    assert code == 0
    assert len(beats) == 5  # one at start + one per graph step
    assert (workdir / "heartbeat").exists()
    call = g.calls[0]
    assert call["thread_id"] == "research-2" and call["resume_thread"] == "research-1"
    assert call["prompt"].startswith("find three trends") and RULES_TEXT in call["prompt"]
    res = parse_result((workdir / "RESULT.yaml").read_text())
    assert res.status == "LIVE" and res.summary == "done" and res.cost_usd == 0.12


def test_worker_writes_partial_and_fails_on_crash(lanes_root, workdir):
    code = run_worker(workdir, lanes_root / "research/PROMPT.md", FakeGraph(error=RuntimeError("model 402")))
    assert code == 1
    res = parse_result((workdir / "RESULT.yaml").read_text())
    assert res.status == "PARTIAL"
    assert "model 402" in res.summary


def test_worker_keeps_result_written_by_the_agent(lanes_root, workdir):
    own = yaml.safe_dump({"schema": "aividio.lane_result/v1", "status": "STOP", "summary": "agent says stop"})
    assert run_worker(workdir, lanes_root / "research/PROMPT.md", FakeGraph(writes_result=own)) == 0
    assert parse_result((workdir / "RESULT.yaml").read_text()).summary == "agent says stop"


def test_worker_replaces_result_left_by_an_earlier_attempt(lanes_root, workdir):
    stale = workdir / "RESULT.yaml"
    stale.write_text(
        yaml.safe_dump({"schema": "aividio.lane_result/v1", "status": "PARTIAL", "summary": "old"})
    )
    os.utime(stale, (1, 1))
    assert run_worker(workdir, lanes_root / "research/PROMPT.md", FakeGraph(summary="new")) == 0
    res = parse_result(stale.read_text())
    assert res.status == "LIVE" and res.summary == "new"


def test_worker_refuses_litigation_prompt_before_graph(tmp_path, workdir):
    p = tmp_path / "bad.md"
    p.write_text("summarise quicklotz manifests")
    g = FakeGraph()
    assert run_worker(workdir, p, g) == 2
    assert g.calls == []
    assert not (workdir / "RESULT.yaml").exists()


def test_worker_default_graph_is_lazy():
    # Importing the worker must not import LangChain: lanes-mcp's own venv does not have it.
    assert "deepagents" not in sys.modules
    assert isinstance(worker.DeepAgentGraph(), worker.GraphRunner)


# --- ORCH-020: lanes-mcp tools, cost ---


def test_start_passes_lanes_mcp_when_configured(lanes_root, workdir):
    r = FakeRunner().on("nohup bash", stdout="5151\n")
    a = DeepagentAdapter(r, lanes_root, python=PY, checkpoint_db=DB, lanes_mcp="/opt/o/.venv/bin/lanes-mcp")
    a.start(lane(workdir=str(workdir)), attempt=1)
    assert "--lanes-mcp /opt/o/.venv/bin/lanes-mcp" in worker_argv(r.calls[0][2])


def test_start_without_lanes_mcp_passes_no_flag(lanes_root, workdir):
    r = FakeRunner().on("nohup bash", stdout="5151\n")
    adapter(r, lanes_root).start(lane(workdir=str(workdir)), attempt=1)
    assert "--lanes-mcp" not in r.calls[0][2]


def test_lane_tools_are_read_only():
    assert worker.LANE_TOOLS == frozenset({"lane_list", "lane_status", "lane_result", "budget_check"})


def test_lanes_mcp_connection_is_stdio_with_limited_env(monkeypatch):
    monkeypatch.setenv("LANES_MCP_CONFIG", "/etc/lanes-mcp/orchestrator.yaml")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret")
    conn = worker.lanes_mcp_connection("/opt/o/.venv/bin/lanes-mcp")
    lanes = conn["lanes"]
    assert lanes["transport"] == "stdio" and lanes["command"] == "/opt/o/.venv/bin/lanes-mcp"
    assert lanes["args"] == []
    assert lanes["env"]["LANES_MCP_CONFIG"] == "/etc/lanes-mcp/orchestrator.yaml"
    assert "OPENROUTER_API_KEY" not in lanes["env"]


class Msg:
    def __init__(self, cost=None, meta=True):
        self.response_metadata = {"token_usage": {"cost": cost}} if meta else {}


def test_attempt_cost_sums_only_new_messages():
    msgs = [Msg(0.5), Msg(None, meta=False), Msg(0.01), Msg(0.02)]
    assert worker.attempt_cost(msgs, start=2) == pytest.approx(0.03)


def test_attempt_cost_is_none_when_no_message_reports_cost():
    assert worker.attempt_cost([Msg(meta=False), Msg(None)], start=0) is None
    assert worker.attempt_cost([Msg(0.5)], start=1) is None


def test_worker_builds_default_graph_with_lanes_mcp(lanes_root, workdir, monkeypatch):
    built = {}

    class Spy(FakeGraph):
        def __init__(self, lanes_mcp=None):
            super().__init__()
            built["lanes_mcp"] = lanes_mcp

    monkeypatch.setattr(worker, "DeepAgentGraph", Spy)
    argv = [
        "--prompt", str(lanes_root / "research/PROMPT.md"), "--workdir", str(workdir),
        "--thread-id", "research-1", "--checkpoint-db", str(workdir / "cp.sqlite"),
        "--model", "m/x", "--lanes-mcp", "/opt/o/.venv/bin/lanes-mcp",
    ]  # fmt: skip
    assert worker.main(argv) == 0
    assert built["lanes_mcp"] == "/opt/o/.venv/bin/lanes-mcp"
