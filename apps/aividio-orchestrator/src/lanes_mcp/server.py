"""MCP tools for the Hermes orchestrator brain (spec 4.3). A guard-rail refusal is returned as data,
{"refused": reason}, so the LLM can read it and choose something else."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from lanes_mcp.guards import Refused

TOOL_NAMES = [
    "lane_list",
    "lane_launch",
    "lane_status",
    "lane_relaunch",
    "lane_result",
    "lane_create",
    "budget_check",
    "needs_connor_add",
    "needs_connor_list",
    "needs_connor_notify",
    "tick_record",
]


_CALLS = threading.Lock()


def _safe(fn: Callable[[], object]) -> object:
    # One tool call at a time: the store's sqlite connection is shared across mcp worker threads.
    with _CALLS:
        try:
            return fn()
        except Refused as e:
            return {"refused": str(e)}


def build_server(service) -> MCPServer:
    mcp = MCPServer("lanes-mcp")

    @mcp.tool()
    def lane_list() -> object:
        """All lanes with runtime, approval, attempts, current handle and month-to-date spend."""
        return _safe(service.list)

    @mcp.tool()
    def lane_launch(lane_id: str) -> object:
        """Validate lane.yaml, run the guard rails, start the lane on its runtime."""
        return _safe(lambda: service.launch(lane_id))

    @mcp.tool()
    def lane_status(lane_id: str) -> object:
        """Liveness, heartbeat age, RESULT.yaml state and the last log lines."""
        return _safe(lambda: service.status(lane_id))

    @mcp.tool()
    def lane_relaunch(lane_id: str, reason: str) -> object:
        """Relaunch only if dead, not done and retries remain."""
        return _safe(lambda: service.relaunch(lane_id, reason))

    @mcp.tool()
    def lane_result(lane_id: str) -> object:
        """Parse RESULT.yaml; when done, complete the kanban task and queue its needs_connor items."""
        return _safe(lambda: service.result(lane_id))

    @mcp.tool()
    def lane_create(draft: dict) -> object:
        """Write a new lane from an approved backlog item; status ready, never started."""
        return _safe(lambda: service.create(draft))

    @mcp.tool()
    def budget_check() -> object:
        """Month-to-date spend vs cap per runtime."""
        return _safe(service.budget)

    @mcp.tool()
    def needs_connor_add(
        question: str, exact_command: str | None = None, lane_id: str | None = None
    ) -> object:
        """Queue one question for Connor, with the exact command or choice he must make."""
        return _safe(lambda: service.needs_connor_add(question, exact_command, lane_id))

    @mcp.tool()
    def needs_connor_list() -> object:
        """Open questions for Connor."""
        return _safe(service.needs_connor_list)

    @mcp.tool()
    def needs_connor_notify() -> object:
        """Send up to 5 not-yet-sent questions to Connor (Telegram). Call once per tick, last."""
        return _safe(service.needs_connor_notify)

    @mcp.tool()
    def tick_record(line: str) -> object:
        """Write this tick's one-line summary (lanes, dead, done, refused, notified) + brain cost."""
        return _safe(lambda: service.tick_record(line))

    return mcp


def main() -> None:
    from lanes_mcp.adapters.deepagent import DeepagentAdapter
    from lanes_mcp.adapters.mac import MacAdapter
    from lanes_mcp.adapters.modal import ModalAdapter
    from lanes_mcp.adapters.vps import VpsAdapter
    from lanes_mcp.backlog import TodoistLabels
    from lanes_mcp.config import load_config
    from lanes_mcp.kanban import Kanban
    from lanes_mcp.runner import SubprocessRunner
    from lanes_mcp.service import LaneService
    from lanes_mcp.store import Store
    from lanes_mcp.usage import OpenRouterUsage

    cfg = load_config(Path(os.environ.get("LANES_MCP_CONFIG", "~/.config/lanes-mcp/orchestrator.yaml")))
    runner = SubprocessRunner()
    service = LaneService(
        cfg,
        Store(cfg.state_db),
        Kanban(runner, cfg.hermes_bin, cfg.kanban_board),
        {
            "vps": VpsAdapter(runner, cfg.ssh_targets, cfg.systemd_scope),
            "mac": MacAdapter(runner, cfg.ssh_targets, cfg.lanes_root),
            "modal": ModalAdapter(runner, cfg.lanes_root),
            "deepagent": DeepagentAdapter(
                runner,
                cfg.lanes_root,
                cfg.deepagent_python,
                cfg.deepagent_checkpoint_db,
                cfg.deepagent_lanes_mcp,
            ),
        },
        runner=runner,
        usage=OpenRouterUsage(cfg.openrouter_key_file) if cfg.openrouter_key_file else None,
        todoist=TodoistLabels(runner, cfg.todoist_bin) if cfg.todoist_bin else None,
    )
    build_server(service).run()
