import json

import pytest

from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.config import Config
from lanes_mcp.guards import Refused
from lanes_mcp.kanban import Kanban
from lanes_mcp.service import LaneService
from lanes_mcp.store import Store
from tests.fakes import FakeRunner

LANE = """\
schema: aividio.lane/v1
id: smoke
goal: prove the vps adapter
source: connor
approved: 2026-11-06
runtime: vps
host: local
workdir: /srv/lanes/smoke
command: sleep 30
max_retries: 1
"""

RESULT_OK = "schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: smoke passed\n"


@pytest.fixture
def env(tmp_path):
    (tmp_path / "lanes" / "smoke").mkdir(parents=True)
    (tmp_path / "lanes" / "smoke" / "lane.yaml").write_text(LANE)
    cfg = Config(
        lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", systemd_scope="system", mode="live"
    )
    r = FakeRunner()
    r.on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    r.on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "ready"}}))
    r.on("kanban list", stdout="[]")
    svc = LaneService(cfg, Store(cfg.state_db), Kanban(r), {"vps": VpsAdapter(r, cfg.ssh_targets, "system")})
    return svc, r, cfg


def test_launch_starts_unit_claims_and_comments(env):
    svc, r, _ = env
    out = svc.launch("smoke")
    assert out == {"lane": "smoke", "task_id": "t_1", "attempt": 1, "runtime": "vps", "ref": "lane-smoke-1"}
    j = r.joined()
    assert any(c.startswith("systemd-run --unit lane-smoke-1") for c in j)
    assert "hermes kanban claim --ttl 1800 t_1" in j
    assert any(c.startswith("hermes kanban comment t_1 launched attempt 1") for c in j)


def test_launch_refuses_while_alive(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", stdout="active\n")
    with pytest.raises(Refused, match="already running"):
        svc.launch("smoke")


def test_launch_refuses_when_paused(env):
    svc, _, cfg = env
    cfg.pause_file.touch()
    with pytest.raises(Refused, match="paused"):
        svc.launch("smoke")


def test_status_reports_dead_without_result(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", code=3, stdout="inactive\n").on("cat --", code=1)
    st = svc.status("smoke")
    assert st["alive"] is False and st["result"] is None and st["done"] is False


def test_result_marks_done_and_completes_task(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout=RESULT_OK)
    res = svc.result("smoke")
    assert res["done"] is True and res["result"]["status"] == "LIVE"
    assert "hermes kanban complete --summary LIVE: smoke passed t_1" in r.joined()


def test_invalid_result_is_reported_not_done(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout="status: LIVE\n")
    res = svc.result("smoke")
    assert res["done"] is False and "invalid" in res["error"]


def test_relaunch_respects_retries(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", code=3, stdout="inactive\n").on("cat --", code=1)
    assert svc.relaunch("smoke", "died")["attempt"] == 2
    with pytest.raises(Refused, match="no retries left"):
        svc.relaunch("smoke", "died again")


def test_relaunch_refuses_when_alive(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", stdout="active\n")
    with pytest.raises(Refused, match="still alive"):
        svc.relaunch("smoke", "why")


def test_list_and_needs_connor(env):
    svc, _, _ = env
    assert [x["lane"] for x in svc.list()] == ["smoke"]
    svc.needs_connor_add("Create the Telegram bot", "open https://t.me/BotFather", lane_id=None)
    assert svc.needs_connor_list()[0]["question"] == "Create the Telegram bot"


def test_shadow_refuses_launch(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"mode": "shadow"})
    with pytest.raises(Refused, match="shadow"):
        svc.launch("smoke")
    assert not any("systemd-run" in c for c in r.joined())


def test_shadow_refuses_relaunch(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"mode": "shadow"})
    with pytest.raises(Refused, match="shadow"):
        svc.relaunch("smoke", "dead")


def test_notify_sends_once(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"notify_target": "telegram"})
    svc.runner = r
    for n in range(7):
        svc.needs_connor_add(f"q{n}", f"cmd{n}")
    out = svc.needs_connor_notify()
    assert out == {"sent": 5, "pending": 2}
    sends = [c for c in r.calls if "send" in c]
    assert len(sends) == 1 and sends[0][:4] == ["hermes", "send", "--to", "telegram"]
    assert "q0" in sends[0][-1] and "cmd0" in sends[0][-1] and "q5" not in sends[0][-1]
    assert svc.needs_connor_notify() == {"sent": 2, "pending": 0}
    assert svc.needs_connor_notify() == {"sent": 0, "pending": 0}


def test_notify_without_target(env):
    svc, r, cfg = env
    svc.needs_connor_add("q", None)
    assert svc.needs_connor_notify() == {"sent": 0, "pending": 1, "reason": "no notify_target"}


def test_notify_failure_keeps_items(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"notify_target": "telegram"})
    svc.runner = r
    r.on("send --to", code=1, stderr="no token")
    svc.needs_connor_add("q", None)
    out = svc.needs_connor_notify()
    assert out["sent"] == 0 and "no token" in out["error"]
    assert len(svc.store.needs_connor_unnotified()) == 1


def test_tick_record_appends(env):
    svc, r, cfg = env
    svc.tick_record("3 lanes, 0 dead, shadow")
    svc.tick_record("second\nline")
    lines = cfg.tick_log.read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("3 lanes, 0 dead, shadow") and lines[0][:4].isdigit()
    assert lines[1].endswith("second line")
