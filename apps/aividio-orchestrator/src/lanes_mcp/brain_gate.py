"""`lanes-mcp-brain-gate`: systemd ExecCondition before each tick. Exit 1 skips the tick (no LLM call)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from lanes_mcp.config import load_config
from lanes_mcp.guards import Refused, check_brain_budget
from lanes_mcp.store import Store


def gate(config_path: Path) -> int:
    cfg = load_config(config_path)
    try:
        check_brain_budget(Store(cfg.state_db), cfg.runtime_caps_usd)
    except Refused as e:
        print(f"tick skipped: {e}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    sys.exit(gate(Path(os.environ.get("LANES_MCP_CONFIG", "~/.config/lanes-mcp/orchestrator.yaml"))))
