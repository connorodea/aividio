import json
from datetime import date

import pytest

from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.backlog import TodoistLabels
from lanes_mcp.config import Config
from lanes_mcp.guards import Refused
from lanes_mcp.kanban import Kanban
from lanes_mcp.schemas import load_lane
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


BACKLOG = """\
# Backlog

## T4 faceless-scout [approved 2026-11-05]
- YouTube discovery

## T5 unapproved follow-up
- needs Connor
"""

DRAFT = {
    "schema": "aividio.lane/v1",
    "id": "fresh",
    "goal": "start the next approved backlog item",
    "source": "lanes/ff-parity/BACKLOG.md#T4",
    "runtime": "vps",
    "host": "local",
    "workdir": "/srv/lanes/fresh",
    "command": "sleep 30",
}


@pytest.fixture
def cenv(env, tmp_path):
    svc, r, cfg = env
    backlog = tmp_path / "repo" / "lanes" / "ff-parity" / "BACKLOG.md"
    backlog.parent.mkdir(parents=True)
    backlog.write_text(BACKLOG)
    cfg.backlogs = [backlog]
    return svc, r, cfg


def test_create_approved_item_writes_ready_lane_and_never_starts(cenv):
    svc, r, cfg = cenv
    out = svc.create(DRAFT)
    assert out == {
        "created": True,
        "lane": "fresh",
        "task_id": "t_1",
        "status": "ready",
        "approved": "2026-11-05",
    }
    lane = load_lane(cfg.lanes_root / "fresh" / "lane.yaml")
    assert lane.approved == date(2026, 11, 5)
    assert any(c.startswith("hermes kanban create fresh") for c in r.joined())
    assert not any("systemd-run" in c or "is-active" in c for c in r.joined())


def test_create_unapproved_item_queues_needs_connor_and_writes_nothing(cenv):
    svc, r, cfg = cenv
    draft = {**DRAFT, "id": "later", "source": "lanes/ff-parity/BACKLOG.md#T5"}
    out = svc.create(draft)
    assert out["created"] is False and out["lane"] == "later"
    assert out["needs_connor"] == svc.needs_connor_list()[0]["id"]
    assert "approv" in svc.needs_connor_list()[0]["question"].lower()
    assert not (cfg.lanes_root / "later" / "lane.yaml").exists()
    assert not any("kanban create" in c for c in r.joined())


def test_create_unapproved_twice_queues_one_needs_connor_item(cenv):
    svc, _, _ = cenv
    draft = {**DRAFT, "id": "later", "source": "lanes/ff-parity/BACKLOG.md#T5"}
    first = svc.create(draft)["needs_connor"]
    assert svc.create(draft)["needs_connor"] == first
    assert len(svc.needs_connor_list()) == 1


def test_create_ignores_approved_date_in_the_draft(cenv):
    svc, _, cfg = cenv
    draft = {**DRAFT, "id": "forged", "source": "lanes/ff-parity/BACKLOG.md#T5", "approved": "2026-11-01"}
    assert svc.create(draft)["created"] is False
    assert not (cfg.lanes_root / "forged" / "lane.yaml").exists()


def test_create_reads_only_configured_backlogs(cenv, tmp_path):
    svc, _, cfg = cenv
    other = tmp_path / "elsewhere" / "BACKLOG.md"
    other.parent.mkdir()
    other.write_text(BACKLOG)
    draft = {**DRAFT, "id": "stray", "source": f"{other}#T4"}
    assert svc.create(draft)["created"] is False
    assert not (cfg.lanes_root / "stray" / "lane.yaml").exists()


TODOIST_DRAFT = {**DRAFT, "id": "from-todoist", "source": "todoist:6hwcF9"}


def test_create_todoist_source_needs_connor_without_a_reader(cenv):
    svc, r, cfg = cenv
    out = svc.create(TODOIST_DRAFT)
    assert out["created"] is False
    assert "no todoist reader" in svc.needs_connor_list()[0]["question"].lower()
    assert not any("task view" in c for c in r.joined())


@pytest.fixture
def tenv(cenv):
    svc, r, cfg = cenv
    svc.todoist = TodoistLabels(r)
    return svc, r, cfg


def test_create_todoist_label_approved_writes_ready_lane(tenv):
    svc, r, cfg = tenv
    r.on("task view id:6hwcF9", stdout=json.dumps({"id": "6hwcF9", "labels": ["orchestrator", "Approved"]}))
    out = svc.create(TODOIST_DRAFT, today=date(2026, 11, 6))
    assert out["created"] is True and out["approved"] == "2026-11-06"
    assert load_lane(cfg.lanes_root / "from-todoist" / "lane.yaml").approved == date(2026, 11, 6)
    assert not any("systemd-run" in c for c in r.joined())


def test_create_todoist_without_label_needs_connor(tenv):
    svc, r, cfg = tenv
    r.on("task view id:6hwcF9", stdout=json.dumps({"id": "6hwcF9", "labels": ["orchestrator"]}))
    out = svc.create(TODOIST_DRAFT)
    assert out["created"] is False
    item = svc.needs_connor_list()[0]
    assert "label `approved`" in item["exact_command"] and "6hwcF9" in item["exact_command"]
    assert not (cfg.lanes_root / "from-todoist" / "lane.yaml").exists()


def test_create_todoist_reader_error_needs_connor(tenv):
    svc, r, cfg = tenv
    r.on("task view id:6hwcF9", code=1, stderr="auth failed")
    assert svc.create(TODOIST_DRAFT)["created"] is False
    assert not (cfg.lanes_root / "from-todoist" / "lane.yaml").exists()


def test_create_todoist_ignores_approved_date_in_the_draft(tenv):
    svc, r, cfg = tenv
    r.on("task view id:6hwcF9", stdout=json.dumps({"id": "6hwcF9", "labels": []}))
    assert svc.create({**TODOIST_DRAFT, "approved": "2026-11-01"})["created"] is False
    assert not (cfg.lanes_root / "from-todoist" / "lane.yaml").exists()


def test_create_accepts_yaml_draft_string(cenv):
    svc, _, cfg = cenv
    text = "\n".join(f"{k}: {v}" for k, v in DRAFT.items())
    assert svc.create(text)["created"] is True
    assert load_lane(cfg.lanes_root / "fresh" / "lane.yaml").goal == DRAFT["goal"]


def test_create_refuses_duplicate_lane(cenv):
    svc, _, _ = cenv
    svc.create(DRAFT)
    with pytest.raises(Refused, match="already exists"):
        svc.create(DRAFT)


def test_create_refuses_litigation_terms(cenv):
    svc, _, cfg = cenv
    draft = {**DRAFT, "id": "bad-lane", "goal": "QuickLotz ingest"}
    with pytest.raises(Refused, match="litigation"):
        svc.create(draft)
    assert not (cfg.lanes_root / "bad-lane" / "lane.yaml").exists()
