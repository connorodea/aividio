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

    @model_validator(mode="after")
    def _default_pause(self) -> Config:
        if self.pause_file is None:
            self.pause_file = self.lanes_root / "PAUSE"
        return self


def load_config(path: Path) -> Config:
    return Config.model_validate(yaml.safe_load(Path(path).expanduser().read_text()))
