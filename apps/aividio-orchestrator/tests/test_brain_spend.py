import json
from pathlib import Path

import pytest

from lanes_mcp.brain_gate import gate
from lanes_mcp.config import Config
from lanes_mcp.guards import Refused
from lanes_mcp.kanban import Kanban
from lanes_mcp.service import LaneService
from lanes_mcp.store import Store
from lanes_mcp.usage import OpenRouterUsage
from tests.fakes import FakeRunner


class FakeUsage:
    def __init__(self, *readings: float | None) -> None:
        self.readings = list(readings)

    def total_usd(self) -> float | None:
        return self.readings.pop(0)


def make(tmp_path, usage, caps=None) -> tuple[LaneService, Config]:
    cfg = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", runtime_caps_usd=caps or {})
    svc = LaneService(cfg, Store(cfg.state_db), Kanban(FakeRunner()), {}, usage=usage)
    return svc, cfg


def test_first_reading_is_baseline_then_delta_is_tick_cost(tmp_path):
    svc, cfg = make(tmp_path, FakeUsage(10.0, 10.25, 10.40))
    assert svc.tick_record("t1")["cost_usd"] == 0.0
    assert svc.tick_record("t2")["cost_usd"] == pytest.approx(0.25)
    assert svc.tick_record("t3")["cost_usd"] == pytest.approx(0.15)
    assert svc.store.month_to_date(runtime="brain") == pytest.approx(0.40)
    last = cfg.tick_log.read_text().splitlines()[-1]
    assert last.endswith("t3 cost=$0.1500 brain_mtd=$0.4000")


def test_usage_drop_rebaselines(tmp_path):
    svc, _ = make(tmp_path, FakeUsage(5.0, 1.0, 1.5))
    svc.tick_record("a")
    assert svc.tick_record("b")["cost_usd"] == 0.0
    assert svc.tick_record("c")["cost_usd"] == pytest.approx(0.5)


def test_unknown_usage_records_nothing(tmp_path):
    svc, cfg = make(tmp_path, FakeUsage(None))
    out = svc.tick_record("x")
    assert out["cost_usd"] is None
    assert svc.store.month_to_date(runtime="brain") == 0.0
    assert cfg.tick_log.read_text().rstrip().endswith("x cost=unknown")


def test_no_usage_source_keeps_old_line(tmp_path):
    svc, cfg = make(tmp_path, None)
    assert svc.tick_record("plain")["cost_usd"] is None
    assert cfg.tick_log.read_text().rstrip().endswith("] plain")


def test_lane_list_refused_over_cap(tmp_path):
    svc, _ = make(tmp_path, None, caps={"brain": 1.0})
    assert svc.list() == []
    svc.store.add_spend("_brain", "brain", 1.0)
    with pytest.raises(Refused, match="brain budget reached"):
        svc.list()


def test_gate_exit_codes(tmp_path):
    cfg_path = tmp_path / "orchestrator.yaml"
    cfg_path.write_text(
        f"lanes_root: {tmp_path}/lanes\nstate_db: {tmp_path}/s.db\nruntime_caps_usd: {{brain: 2.0}}\n"
    )
    assert gate(cfg_path) == 0
    Store(tmp_path / "s.db").add_spend("_brain", "brain", 2.5)
    assert gate(cfg_path) == 1


def test_gate_without_cap_passes(tmp_path):
    cfg_path = tmp_path / "orchestrator.yaml"
    cfg_path.write_text(f"lanes_root: {tmp_path}/lanes\nstate_db: {tmp_path}/s.db\n")
    Store(tmp_path / "s.db").add_spend("_brain", "brain", 99.0)
    assert gate(cfg_path) == 0


def test_openrouter_usage_reads_key_file_and_parses(tmp_path):
    key = tmp_path / "key"
    key.write_text("sk-test\n")
    seen = {}

    def fetch(url: str, headers: dict) -> bytes:
        seen.update(url=url, headers=headers)
        return json.dumps({"data": {"usage": 3.5, "limit": None}}).encode()

    assert OpenRouterUsage(key, fetch=fetch).total_usd() == 3.5
    assert seen["url"] == "https://openrouter.ai/api/v1/key"
    assert seen["headers"]["Authorization"] == "Bearer sk-test"


@pytest.mark.parametrize("body", [b"not json", b'{"data": {}}', b'{"data": {"usage": "x"}}'])
def test_openrouter_usage_bad_body_is_none(tmp_path, body):
    key = tmp_path / "key"
    key.write_text("sk-test")
    assert OpenRouterUsage(key, fetch=lambda u, h: body).total_usd() is None


def test_openrouter_usage_fetch_error_and_missing_key_are_none(tmp_path):
    key = tmp_path / "key"
    key.write_text("sk-test")

    def boom(url, headers):
        raise OSError("down")

    assert OpenRouterUsage(key, fetch=boom).total_usd() is None
    assert OpenRouterUsage(Path(tmp_path / "missing"), fetch=boom).total_usd() is None


def test_config_openrouter_key_file(tmp_path):
    c = Config(lanes_root=tmp_path, state_db=tmp_path / "s.db", openrouter_key_file=tmp_path / "k")
    assert c.openrouter_key_file == tmp_path / "k"
    assert Config(lanes_root=tmp_path, state_db=tmp_path / "s.db").openrouter_key_file is None
