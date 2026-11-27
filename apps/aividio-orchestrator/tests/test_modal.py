import json
import os

import pytest

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.adapters.modal import ModalAdapter
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner


def lane(**over):
    data = dict(
        schema="aividio.lane/v1",
        id="fanout",
        goal="g",
        source="connor",
        approved="2026-11-06",
        runtime="modal",
        command="fanout run manifest.jsonl",
        max_runtime_h=1,
    )
    data.update(over)
    return Lane.model_validate(data)


@pytest.fixture
def workdir(tmp_path):
    w = tmp_path / "fanout"
    w.mkdir()
    (w / "manifest.jsonl").write_text('{"id": "n1", "prompt": "hi"}\n')
    return w


@pytest.fixture
def lanes_root(tmp_path):
    d = tmp_path / "lanes" / "fanout"
    d.mkdir(parents=True)
    (d / "PROMPT.md").write_text("do the thing")
    return tmp_path / "lanes"


def adapter(r, lanes_root=None):
    return ModalAdapter(r, lanes_root)


def test_start_fanout_runs_nohup_with_profile(workdir):
    log = f"{workdir}/.lanes/fanout-2.log"
    results = f"{workdir}/.lanes/fanout-2.results.jsonl"
    r = FakeRunner().on("nohup bash", stdout="4242\n")
    h = adapter(r).start(lane(workdir=str(workdir)), attempt=2)
    assert h == Handle("modal", None, "4242", 2, h.started_at, log)
    argv = r.calls[0]
    assert argv[:2] == ["bash", "-lc"]
    cmd = argv[2]
    assert cmd.startswith("nohup bash -c ")
    assert cmd.endswith("< /dev/null & echo $!")
    assert f"cd {workdir}" in cmd
    assert "export MODAL_PROFILE=connorodea" in cmd
    assert "fanout run manifest.jsonl" in cmd
    assert f"--out {results}" in cmd
    assert f"> {log}" in cmd


def test_start_supports_modal_run(workdir):
    r = FakeRunner().on("nohup bash", stdout="7\n")
    h = adapter(r).start(lane(workdir=str(workdir), command="modal run app.py"), attempt=1)
    assert h.ref == "7"
    cmd = r.calls[0][2]
    assert "modal run app.py" in cmd
    assert "--out" not in cmd


def test_start_keeps_an_explicit_out(workdir):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r).start(
        lane(workdir=str(workdir), command="fanout run manifest.jsonl --out custom.jsonl"), attempt=1
    )
    cmd = r.calls[0][2]
    assert cmd.count("--out") == 1
    assert "custom.jsonl" in cmd
    assert "fanout-1.results.jsonl" not in cmd


def test_start_keeps_an_explicit_out_equals_form(workdir):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r).start(
        lane(workdir=str(workdir), command="fanout run manifest.jsonl --out=custom.jsonl"), attempt=1
    )
    assert "fanout-1.results.jsonl" not in r.calls[0][2]


@pytest.mark.parametrize("command", ["fanout deploy", "fanout ping", "modal deploy", "bash -lc true"])
def test_start_refuses_anything_but_run(workdir, command):
    with pytest.raises(AdapterError, match="fanout run|modal run"):
        adapter(FakeRunner()).start(lane(workdir=str(workdir), command=command), attempt=1)


def test_start_refuses_a_lane_that_overrides_the_profile(workdir):
    with pytest.raises(AdapterError, match="MODAL_PROFILE"):
        adapter(FakeRunner()).start(
            lane(workdir=str(workdir), command="MODAL_PROFILE=other fanout run manifest.jsonl"), attempt=1
        )


def test_start_refuses_a_missing_manifest(workdir):
    with pytest.raises(AdapterError, match="manifest"):
        adapter(FakeRunner()).start(lane(workdir=str(workdir), command="fanout run nope.jsonl"), attempt=1)


def test_start_checks_the_manifest_contents(workdir, monkeypatch):
    seen = []
    monkeypatch.setattr("lanes_mcp.adapters.modal.check_litigation", lambda *texts: seen.append(texts))
    adapter(FakeRunner().on("nohup bash", stdout="1\n")).start(lane(workdir=str(workdir)), attempt=1)
    assert seen and "n1" in seen[0][0]


def test_start_from_prompt_file_writes_a_single_task_manifest(workdir, lanes_root):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r, lanes_root).start(lane(workdir=str(workdir), command=None, prompt_file="PROMPT.md"), attempt=1)
    manifest = workdir / ".lanes" / "fanout-1.manifest.jsonl"
    assert json.loads(manifest.read_text()) == {"id": "fanout", "prompt": "do the thing"}
    assert f"fanout run {manifest}" in r.calls[0][2]


def test_start_from_prompt_file_needs_lanes_root(workdir):
    with pytest.raises(AdapterError, match="lanes_root"):
        adapter(FakeRunner()).start(
            lane(workdir=str(workdir), command=None, prompt_file="PROMPT.md"), attempt=1
        )


def test_start_missing_prompt_file_raises(lanes_root, workdir):
    (lanes_root / "fanout" / "PROMPT.md").unlink()
    with pytest.raises(AdapterError, match="cannot read prompt"):
        adapter(FakeRunner(), lanes_root).start(
            lane(workdir=str(workdir), command=None, prompt_file="PROMPT.md"), attempt=1
        )


def test_start_failure_raises(workdir):
    r = FakeRunner().on("nohup bash", code=1, stderr="bash: fanout: command not found")
    with pytest.raises(AdapterError, match="start modal lane fanout"):
        adapter(r).start(lane(workdir=str(workdir)), attempt=1)


def test_start_without_pid_raises(workdir):
    r = FakeRunner().on("nohup bash", stdout="")
    with pytest.raises(AdapterError, match="no pid"):
        adapter(r).start(lane(workdir=str(workdir)), attempt=1)


@pytest.mark.parametrize("code,alive", [(0, True), (1, False), (255, False)])
def test_alive_uses_kill_zero(code, alive):
    r = FakeRunner().on("kill -0 4242", code=code, stderr="no such process")
    assert ModalAdapter(r).alive(Handle("modal", None, "4242", 1, 0.0)) is alive
    assert r.calls[0] == ["kill", "-0", "4242"]


def test_alive_rejects_a_non_pid_ref():
    r = FakeRunner()
    assert ModalAdapter(r).alive(Handle("modal", None, "ap-abc", 1, 0.0)) is False
    assert r.calls == []


def test_logs_tail_the_lane_log():
    r = FakeRunner().on("tail -n 5", stdout="line one\nline two\n")
    h = Handle("modal", None, "4242", 1, 0.0, "/tmp/fanout/.lanes/fanout-1.log")
    assert ModalAdapter(r).logs(h, 5) == "line one\nline two\n"
    assert r.calls[0] == ["tail", "-n", "5", "/tmp/fanout/.lanes/fanout-1.log"]


def test_logs_without_log_path_is_empty():
    r = FakeRunner()
    assert ModalAdapter(r).logs(Handle("modal", None, "4242", 1, 0.0)) == ""
    assert r.calls == []


def test_stop_kills_the_pid():
    r = FakeRunner()
    ModalAdapter(r).stop(Handle("modal", None, "4242", 1, 0.0))
    assert r.calls[0] == ["kill", "-TERM", "4242"]


def test_stop_ignores_a_non_pid_ref():
    r = FakeRunner()
    ModalAdapter(r).stop(Handle("modal", None, "ap-abc", 1, 0.0))
    assert r.calls == []


def test_read_and_mtime_use_the_local_workdir(workdir):
    (workdir / "RESULT.yaml").write_text("status: LIVE\n")
    (workdir / "heartbeat").write_text("")
    os.utime(workdir / "heartbeat", (1700, 1700))
    a = ModalAdapter(FakeRunner())
    assert a.read(lane(workdir=str(workdir)), "RESULT.yaml") == "status: LIVE\n"
    assert a.mtime(lane(workdir=str(workdir)), "heartbeat") == 1700.0


def test_read_and_mtime_missing_return_none(workdir):
    a = ModalAdapter(FakeRunner())
    assert a.read(lane(workdir=str(workdir)), "RESULT.yaml") is None
    assert a.mtime(lane(workdir=str(workdir)), "heartbeat") is None


def test_start_finds_the_manifest_after_options(workdir):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r).start(
        lane(workdir=str(workdir), command="fanout run --concurrency 4 --out=o.jsonl --yes manifest.jsonl"),
        attempt=1,
    )
    assert "manifest.jsonl" in r.calls[0][2]


def test_start_refuses_options_without_a_manifest(workdir):
    with pytest.raises(AdapterError, match="manifest path"):
        adapter(FakeRunner()).start(lane(workdir=str(workdir), command="fanout run --out o.jsonl"), attempt=1)


def test_service_launch_records_the_modal_pid(tmp_path, workdir):
    from lanes_mcp.config import Config
    from lanes_mcp.kanban import Kanban
    from lanes_mcp.service import LaneService
    from lanes_mcp.store import Store

    d = tmp_path / "lanes" / "fanout"
    d.mkdir(parents=True)
    (d / "lane.yaml").write_text(
        "schema: aividio.lane/v1\nid: fanout\ngoal: g\nsource: connor\napproved: 2026-11-06\n"
        f"runtime: modal\nworkdir: {workdir}\ncommand: fanout run manifest.jsonl\nmax_retries: 1\n"
    )
    cfg = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", mode="live")
    r = FakeRunner().on("nohup bash", stdout="4242\n")
    r.on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    r.on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "ready"}}))
    store = Store(cfg.state_db)
    svc = LaneService(cfg, store, Kanban(r), {"modal": ModalAdapter(r, cfg.lanes_root)})
    svc.launch("fanout")
    handle = store.active_handle("fanout")[1]
    assert (handle.runtime, handle.ref) == ("modal", "4242")
    assert handle.log_path == f"{workdir}/.lanes/fanout-1.log"
