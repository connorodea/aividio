import shlex

import pytest

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner


def lane(host="hermes-1"):
    return Lane.model_validate(
        dict(
            schema="aividio.lane/v1",
            id="smoke",
            goal="g",
            source="connor",
            approved="2026-11-06",
            runtime="vps",
            host=host,
            workdir="/srv/lanes/smoke",
            command="sleep 30 && echo done",
            max_runtime_h=1,
        )
    )


def test_start_over_ssh_uses_systemd_run():
    r = FakeRunner()
    a = VpsAdapter(r, ssh_targets={"hermes-1": "HetznerVS-Hermes-1"}, scope="system")
    h = a.start(lane(), attempt=2)
    assert h == Handle("vps", "hermes-1", "lane-smoke-2", 2, h.started_at)
    argv = r.calls[0]
    assert argv[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert argv[5] == "HetznerVS-Hermes-1"
    remote = shlex.split(argv[6])
    assert remote[:3] == ["systemd-run", "--unit", "lane-smoke-2"]
    assert "--property=RuntimeMaxSec=3600" in remote
    assert "--working-directory=/srv/lanes/smoke" in remote
    assert remote[-3:] == ["bash", "-lc", "sleep 30 && echo done"]


def test_local_host_runs_without_ssh_and_user_scope():
    r = FakeRunner()
    VpsAdapter(r, ssh_targets={"local": "local"}, scope="user").start(lane("local"), attempt=1)
    assert r.calls[0][:3] == ["systemd-run", "--user", "--unit"]


def test_start_failure_raises():
    r = FakeRunner().on("systemd-run", code=1, stderr="Failed to start transient service")
    with pytest.raises(AdapterError, match="transient"):
        VpsAdapter(r, ssh_targets={"local": "local"}).start(lane("local"), attempt=1)


@pytest.mark.parametrize(
    "state,alive", [("active", True), ("activating", True), ("inactive", False), ("", False)]
)
def test_alive(state, alive):
    r = FakeRunner().on("is-active", code=0 if alive else 3, stdout=state + "\n")
    a = VpsAdapter(r, ssh_targets={"local": "local"}, scope="system")
    assert a.alive(Handle("vps", "local", "lane-smoke-1", 1, 0.0)) is alive


def test_read_and_mtime():
    r = (
        FakeRunner()
        .on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout="status: LIVE\n")
        .on("stat -c %Y", stdout="1700\n")
    )
    a = VpsAdapter(r, ssh_targets={"hermes-1": "h1"}, scope="system")
    assert a.read(lane(), "RESULT.yaml") == "status: LIVE\n"
    assert a.mtime(lane(), "heartbeat") == 1700.0


def test_read_missing_returns_none():
    r = FakeRunner().on("cat --", code=1, stderr="No such file")
    assert VpsAdapter(r, ssh_targets={"hermes-1": "h1"}).read(lane(), "RESULT.yaml") is None
