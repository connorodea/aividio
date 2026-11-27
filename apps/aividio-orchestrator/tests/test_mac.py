import pytest

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.adapters.mac import MacAdapter
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner

WORKDIR = "/Volumes/ToshibaODEA/lanes/ff-build"
LOG = f"{WORKDIR}/.lanes/ff-build-2.log"
ENV_UNSET = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "GITHUB_TOKEN")


def lane(**over):
    data = dict(
        schema="aividio.lane/v1",
        id="ff-build",
        goal="g",
        source="connor",
        approved="2026-11-06",
        runtime="mac",
        workdir=WORKDIR,
        prompt_file="PROMPT.md",
        model="opus",
    )
    data.update(over)
    return Lane.model_validate(data)


@pytest.fixture
def lanes_root(tmp_path):
    d = tmp_path / "ff-build"
    d.mkdir()
    (d / "PROMPT.md").write_text("do the thing")
    return tmp_path


def adapter(r, target="connors-mac", lanes_root=None):
    return MacAdapter(r, {"mac": target}, lanes_root)


def test_start_over_ssh_runs_nohup_claude(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="4242\n")
    h = adapter(r, lanes_root=lanes_root).start(lane(), attempt=2)
    assert h == Handle("mac", "connors-mac", "4242", 2, h.started_at, LOG)
    argv = r.calls[0]
    assert argv[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert argv[5] == "connors-mac"
    cmd = argv[6]
    assert cmd.startswith("nohup bash -c ")
    assert cmd.endswith("< /dev/null & echo $!")
    assert "do the thing" in cmd
    assert "claude -p" in cmd
    assert "--model opus" in cmd
    assert f"> {LOG}" in cmd
    for name in ENV_UNSET:
        assert name in cmd
    assert cmd.index("unset ") < cmd.index("claude -p")


def test_start_scrubs_env_before_claude(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r, lanes_root=lanes_root).start(lane(), attempt=1)
    cmd = r.calls[0][6]
    assert "unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL GITHUB_TOKEN" in cmd
    assert cmd.index("unset ") < cmd.index("claude -p")


def test_start_omits_model_when_lane_has_none(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r, lanes_root=lanes_root).start(lane(model=None), attempt=1)
    assert "--model" not in r.calls[0][6]


def test_start_quotes_prompt_text(lanes_root):
    (lanes_root / "ff-build" / "PROMPT.md").write_text("it's fine")
    r = FakeRunner().on("nohup bash", stdout="1\n")
    adapter(r, lanes_root=lanes_root).start(lane(), attempt=1)
    assert "it" in r.calls[0][6] and "fine" in r.calls[0][6]


def test_local_mac_target_runs_without_ssh(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="99\n")
    adapter(r, target="local", lanes_root=lanes_root).start(lane(), attempt=1)
    assert r.calls[0][:2] == ["bash", "-lc"]


def test_default_mac_ssh_target_is_mac(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="1\n")
    MacAdapter(r, {}, lanes_root).start(lane(), attempt=1)
    assert r.calls[0][5] == "mac"


def test_start_unreachable_mac_raises(lanes_root):
    r = FakeRunner().on("ssh", code=255, stderr="ssh: connect to host mac port 22: No route to host")
    with pytest.raises(AdapterError, match="mac unreachable"):
        adapter(r, lanes_root=lanes_root).start(lane(), attempt=1)


def test_start_remote_failure_raises(lanes_root):
    r = FakeRunner().on("ssh", code=1, stderr="bash: claude: command not found")
    with pytest.raises(AdapterError, match="start mac lane ff-build"):
        adapter(r, lanes_root=lanes_root).start(lane(), attempt=1)


def test_start_without_pid_raises(lanes_root):
    r = FakeRunner().on("nohup bash", stdout="")
    with pytest.raises(AdapterError, match="no pid"):
        adapter(r, lanes_root=lanes_root).start(lane(), attempt=1)


def test_start_needs_prompt_file(lanes_root):
    with pytest.raises(AdapterError, match="prompt_file"):
        adapter(FakeRunner(), lanes_root=lanes_root).start(lane(prompt_file=None, command="x"), 1)


def test_start_needs_lanes_root():
    with pytest.raises(AdapterError, match="lanes_root"):
        adapter(FakeRunner()).start(lane(), 1)


def test_start_missing_prompt_file_raises(lanes_root):
    (lanes_root / "ff-build" / "PROMPT.md").unlink()
    with pytest.raises(AdapterError, match="cannot read prompt"):
        adapter(FakeRunner(), lanes_root=lanes_root).start(lane(), 1)


@pytest.mark.parametrize("code,alive", [(0, True), (1, False)])
def test_alive_uses_kill_zero(code, alive):
    r = FakeRunner().on("kill -0 4242", code=code, stderr="no such process")
    a = adapter(r)
    assert a.alive(Handle("mac", "connors-mac", "4242", 1, 0.0, LOG)) is alive
    assert r.calls[0][5] == "connors-mac"
    assert r.calls[0][6] == "kill -0 4242"


def test_alive_unreachable_mac_raises_instead_of_dead():
    r = FakeRunner().on("kill -0", code=255, stderr="ssh: connect to host mac port 22: Operation timed out")
    with pytest.raises(AdapterError, match="mac unreachable"):
        adapter(r).alive(Handle("mac", "connors-mac", "4242", 1, 0.0, LOG))


def test_relaunch_keeps_handle_while_mac_unreachable(tmp_path):
    import json

    from lanes_mcp.config import Config
    from lanes_mcp.kanban import Kanban
    from lanes_mcp.service import LaneService
    from lanes_mcp.store import Store

    d = tmp_path / "lanes" / "ff-build"
    d.mkdir(parents=True)
    (d / "PROMPT.md").write_text("do the thing")
    (d / "lane.yaml").write_text(
        "schema: aividio.lane/v1\nid: ff-build\ngoal: g\nsource: connor\napproved: 2026-11-06\n"
        f"runtime: mac\nworkdir: {WORKDIR}\nprompt_file: PROMPT.md\nmax_retries: 2\n"
    )
    cfg = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", mode="live")
    r = FakeRunner().on("nohup bash", stdout="4242\n")
    r.on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    r.on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "ready"}}))
    store = Store(cfg.state_db)
    svc = LaneService(cfg, store, Kanban(r), {"mac": MacAdapter(r, cfg.ssh_targets, cfg.lanes_root)})
    svc.launch("ff-build")
    r.on("ssh", code=255, stderr="ssh: connect to host mac port 22: No route to host")
    with pytest.raises(AdapterError, match="mac unreachable"):
        svc.relaunch("ff-build", "heartbeat stale")
    assert store.active_handle("ff-build")[1].ref == "4242"
    assert store.attempts("ff-build") == 1


def test_alive_rejects_non_pid_ref_without_ssh():
    r = FakeRunner()
    a = adapter(r)
    assert a.alive(Handle("mac", "connors-mac", "app-123", 1, 0.0)) is False
    assert r.calls == []


def test_logs_tail_the_lane_log():
    r = FakeRunner().on("tail -n 5", stdout="line one\nline two\n")
    h = Handle("mac", "connors-mac", "4242", 1, 0.0, LOG)
    assert adapter(r).logs(h, 5) == "line one\nline two\n"
    assert r.calls[0][6] == f"tail -n 5 {LOG}"


def test_logs_without_log_path_is_empty():
    r = FakeRunner()
    assert adapter(r).logs(Handle("mac", "connors-mac", "4242", 1, 0.0)) == ""
    assert r.calls == []


def test_stop_kills_the_pid():
    r = FakeRunner()
    adapter(r).stop(Handle("mac", "connors-mac", "4242", 1, 0.0, LOG))
    assert r.calls[0][6] == "kill -TERM 4242"


def test_read_and_mtime_use_macos_stat():
    r = (
        FakeRunner()
        .on(f"cat {WORKDIR}/RESULT.yaml", stdout="status: LIVE\n")
        .on(f"stat -f %m {WORKDIR}/heartbeat", stdout="1700\n")
    )
    a = adapter(r)
    assert a.read(lane(), "RESULT.yaml") == "status: LIVE\n"
    assert a.mtime(lane(), "heartbeat") == 1700.0


@pytest.mark.parametrize("code", [1, 255])
def test_read_missing_returns_none(code):
    r = FakeRunner().on("cat", code=code, stderr="No such file")
    assert adapter(r).read(lane(), "RESULT.yaml") is None


def test_mtime_missing_or_garbage_returns_none():
    for reply in (FakeRunner().on("stat", code=1), FakeRunner().on("stat", stdout="later\n")):
        assert adapter(reply).mtime(lane(), "heartbeat") is None
