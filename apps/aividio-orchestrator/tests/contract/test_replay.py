"""Contract test (spec 9): replay one tick transcript through the lanes-mcp tools.

The fixture is a tick transcribed by hand from the ``orchestrator-tick`` skill (no recorder exists
yet): the tool calls in skill order, with the observations the adapters saw. Fake adapters replay
those observations (alive, heartbeat age, files) so the run is deterministic and offline. The
assertion is on the kanban transitions, because those are the state the next tick depends on.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from lanes_mcp.adapters.base import Handle
from lanes_mcp.config import Config
from lanes_mcp.kanban import Kanban
from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane
from lanes_mcp.server import build_server
from lanes_mcp.service import LaneService
from lanes_mcp.store import Store
from tests.fakes import FakeRunner

FIXTURE = Path(__file__).parent / "fixtures" / "tick-2026-11-06.json"


class FakeAdapter:
    """Replays the observations recorded in the transcript. No ssh, no subprocess, no network."""

    runtime = "vps"

    def __init__(self, observations: dict[str, dict]) -> None:
        self.observations = observations

    def _lane_id(self, handle: Handle) -> str:
        for lane_id in self.observations:
            if handle.ref == f"fake-{lane_id}-{handle.attempt}":
                return lane_id
        raise AssertionError(f"no recorded lane for handle {handle.ref}")

    def start(self, lane: Lane, attempt: int) -> Handle:
        return Handle(self.runtime, lane.host, f"fake-{lane.id}-{attempt}", attempt, time.time())

    def alive(self, handle: Handle) -> bool:
        return bool(self.observations[self._lane_id(handle)].get("alive", False))

    def logs(self, handle: Handle, n: int = 20) -> str:
        return ""

    def stop(self, handle: Handle) -> None:
        return None

    def read(self, lane: Lane, relpath: str) -> str | None:
        return self.observations.get(lane.id, {}).get("files", {}).get(relpath)

    def mtime(self, lane: Lane, relpath: str) -> float | None:
        age = self.observations.get(lane.id, {}).get("heartbeat_age_s")
        return None if age is None else time.time() - age


class RecordingKanban(Kanban):
    """The real kanban argv plus a semantic record of the transitions to compare with the fixture."""

    def __init__(self, runner: Runner) -> None:
        super().__init__(runner)
        self.events: list[tuple[str, ...]] = []

    def ensure(self, lane: Lane) -> str:
        self.events.append(("create", lane.id))
        return super().ensure(lane)

    def claim(self, task_id: str, ttl: int = 1800) -> None:
        self.events.append(("claim", task_id))
        super().claim(task_id, ttl)

    def comment(self, task_id: str, text: str) -> None:
        self.events.append(("comment", task_id, text))
        super().comment(task_id, text)

    def complete(self, task_id: str, summary: str) -> None:
        self.events.append(("complete", task_id, summary))
        super().complete(task_id, summary)

    def block(self, task_id: str, reason: str, kind: str = "needs_input") -> None:
        self.events.append(("block", task_id, reason))
        super().block(task_id, reason, kind)

    def unblock(self, task_id: str) -> None:
        self.events.append(("unblock", task_id))
        super().unblock(task_id)


def _write_lanes(tmp_path: Path, fixture: dict) -> None:
    for lane_id, text in fixture["lanes"].items():
        lane_dir = tmp_path / "lanes" / lane_id
        lane_dir.mkdir(parents=True)
        (lane_dir / "lane.yaml").write_text(text)


def _seed_store(store: Store, fixture: dict) -> None:
    for lane_id, seed in fixture["seed"].items():
        for attempt in range(1, seed.get("attempts", 1) + 1):
            handle = Handle("vps", None, f"fake-{lane_id}-{attempt}", attempt, 0.0)
            store.record_start(lane_id, seed["task_id"], handle)


def _replay(
    fixture: dict, tmp_path: Path, mode: str | None = None
) -> tuple[dict[str, dict], RecordingKanban, Store, Config]:
    _write_lanes(tmp_path, fixture)
    cfg = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", mode=mode or fixture["mode"])
    store = Store(cfg.state_db)
    _seed_store(store, fixture)
    runner = FakeRunner()
    for needle, payload in fixture["kanban_replies"].items():
        runner.on(needle, stdout=json.dumps(payload))
    kanban = RecordingKanban(runner)
    adapter = FakeAdapter(fixture["observations"])
    server = build_server(LaneService(cfg, store, kanban, {"vps": adapter}))

    replies: dict[str, dict] = {}

    async def replay() -> None:
        for step in fixture["transcript"]:
            args = step.get("args", {})
            out = await server.call_tool(step["tool"], args)
            replies[f"{step['tool']}:{args.get('lane_id', '')}"] = json.loads(out.content[0].text)

    asyncio.run(replay())
    return replies, kanban, store, cfg


def _assert_matches(got: dict, want: dict) -> None:
    for key, value in want.items():
        if key.endswith("_prefix"):
            assert str(got[key.removesuffix("_prefix")]).startswith(value)
        else:
            assert got[key] == value, f"{key}: {got[key]!r} != {value!r}"


def test_recorded_tick_replays_to_the_same_kanban_transitions(tmp_path):
    fixture = json.loads(FIXTURE.read_text())
    replies, kanban, store, cfg = _replay(fixture, tmp_path)

    assert [list(event) for event in kanban.events] == fixture["expected"]["kanban"]
    assert [item["question"] for item in store.needs_connor_list()] == fixture["expected"]["needs_connor"]
    assert cfg.tick_log.read_text().splitlines()[-1].endswith(fixture["expected"]["tick_line"])
    for lane_id, want in fixture["expected"]["status"].items():
        _assert_matches(replies[f"lane_status:{lane_id}"], want)


def test_recorded_tick_uses_only_the_tick_tools(tmp_path):
    fixture = json.loads(FIXTURE.read_text())
    tools = [step["tool"] for step in fixture["transcript"]]

    assert tools[0] == "lane_list"
    assert tools[-1] == "tick_record"
    assert "lane_launch" not in tools
    assert "lane_relaunch" in tools and "lane_result" in tools


def test_recorded_tick_in_shadow_mode_observes_but_never_launches(tmp_path):
    fixture = json.loads(FIXTURE.read_text())
    replies, kanban, store, cfg = _replay(fixture, tmp_path, mode="shadow")

    assert replies["lane_relaunch:gamma"]["refused"].startswith("shadow mode: relaunch")
    assert [list(event) for event in kanban.events] == fixture["expected"]["kanban"][:1]
    assert store.task_id("gamma") == "t_gamma"
    assert cfg.tick_log.read_text().splitlines()[-1].endswith(fixture["expected"]["tick_line"])
