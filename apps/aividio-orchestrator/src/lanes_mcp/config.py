"""orchestrator.yaml: where lanes live, caps, ssh targets. No secrets in this file."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from lanes_mcp.guards import DEFAULT_DEPLOY_PATTERNS


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes_root: Path
    state_db: Path
    pause_file: Path | None = None
    runtime_caps_usd: dict[str, float] = {}
    deploy_patterns: list[str] = DEFAULT_DEPLOY_PATTERNS
    ssh_targets: dict[str, str] = {"local": "local"}
    systemd_scope: Literal["user", "system"] = "user"
    hermes_bin: str = "hermes"
    kanban_board: str | None = None
    mode: Literal["shadow", "live"] = "shadow"  # spec 7.3: no launches until 6 clean shadow ticks
    notify_target: str | None = None  # hermes send target, e.g. "telegram" (home channel)
    tick_log: Path | None = None
    openrouter_key_file: Path | None = None  # brain cost source (spec 6); a file path, never the key
    deepagent_python: str | None = None  # venv python with deploy/deepagent/requirements.txt (DEC-ORCH-0001)
    deepagent_checkpoint_db: Path | None = None  # LangGraph SQLite checkpointer (default under lanes_root)
    deepagent_lanes_mcp: str | None = (
        None  # lanes-mcp binary: deepagent lanes' read-only tools; None = no tools
    )
    backlogs: list[Path] = []  # spec 5.5: the only files lane_create reads approval markers from
    todoist_bin: str | None = None  # `td` CLI for todoist:<id> approval labels; None = no Todoist reader

    @model_validator(mode="after")
    def _defaults(self) -> Config:
        if self.pause_file is None:
            self.pause_file = self.lanes_root / "PAUSE"
        if self.tick_log is None:
            self.tick_log = self.lanes_root / "ticks.log"
        if self.deepagent_checkpoint_db is None:
            self.deepagent_checkpoint_db = self.lanes_root / "deepagent.sqlite"
        return self


def load_config(path: Path) -> Config:
    return Config.model_validate(yaml.safe_load(Path(path).expanduser().read_text()))
