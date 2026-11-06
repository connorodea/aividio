from datetime import UTC, datetime

from lanes_mcp.adapters.base import Handle
from lanes_mcp.store import Store


def h(attempt=1):
    return Handle("vps", "local", f"lane-x-{attempt}", attempt, 100.0)


def test_handles_roundtrip(tmp_path):
    s = Store(tmp_path / "state.db")
    assert s.active_handle("x") is None
    s.record_start("x", "t_1", h())
    task_id, handle = s.active_handle("x")
    assert task_id == "t_1" and handle == h()
    assert s.attempts("x") == 1
    s.close_handle("x")
    assert s.active_handle("x") is None
    assert s.attempts("x") == 1
    assert s.task_id("x") == "t_1"


def test_month_to_date_spend(tmp_path):
    s = Store(tmp_path / "state.db")
    now = datetime(2026, 11, 20, tzinfo=UTC)
    s.add_spend("a", "modal", 3.0, ts=datetime(2026, 11, 2, tzinfo=UTC).timestamp())
    s.add_spend("a", "modal", 2.0, ts=datetime(2026, 10, 30, tzinfo=UTC).timestamp())
    s.add_spend("b", "vps", 1.0, ts=datetime(2026, 11, 3, tzinfo=UTC).timestamp())
    assert s.month_to_date(runtime="modal", now=now) == 3.0
    assert s.month_to_date(lane_id="b", now=now) == 1.0
    assert s.month_to_date(now=now) == 4.0


def test_needs_connor_queue(tmp_path):
    s = Store(tmp_path / "state.db")
    s.needs_connor_add("Log in to Tailscale", "tailscale up", lane_id="mac-link")
    s.needs_connor_add("Same question again", None)
    items = s.needs_connor_list()
    assert [i["question"] for i in items] == ["Log in to Tailscale", "Same question again"]
    assert items[0]["exact_command"] == "tailscale up"
    s.needs_connor_resolve(items[0]["id"])
    assert len(s.needs_connor_list()) == 1
