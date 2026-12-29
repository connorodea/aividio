"""Lane and lane-result contracts: aividio.lane/v1 and aividio.lane_result/v1 (spec 4.5, 4.6)."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LANE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class DoneWhen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_status_in: list[Literal["LIVE", "STOP"]] = ["LIVE", "STOP"]


class Lane(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_id: Literal["aividio.lane/v1"] = Field(alias="schema")
    id: str
    goal: str
    owner: str = "Connor"
    approved: date | None = None
    source: str
    runtime: Literal["mac", "modal", "vps", "deepagent"]
    host: str | None = None
    workdir: str
    command: str | None = None
    prompt_file: str | None = None
    model: str | None = None
    deploy_rule: str | None = None
    budget_usd_month: float = 20.0
    max_runtime_h: float = 6.0
    max_retries: int = 2
    done_when: DoneWhen = DoneWhen()
    heartbeat_file: str = "heartbeat"
    result_file: str = "RESULT.yaml"
    hard_rules: list[str] = ["litigation_hold", "no_deploy", "no_delete", "no_force_push"]

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not LANE_ID.match(v):
            raise ValueError(f"lane id {v!r} must match {LANE_ID.pattern}")
        return v

    @model_validator(mode="after")
    def _runtime_fields(self) -> Lane:
        if not (self.command or self.prompt_file):
            raise ValueError("lane needs command or prompt_file")
        if self.runtime == "vps" and not (self.host and self.command):
            raise ValueError("vps lane needs host and command")
        if self.runtime == "deepagent" and not self.prompt_file:
            raise ValueError("deepagent lane needs prompt_file")
        return self


class NeedsConnor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str
    exact_command: str | None = None


class PullRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: int
    merged: bool = False


class LaneResult(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_id: Literal["aividio.lane_result/v1"] = Field(alias="schema")
    status: Literal["LIVE", "STOP", "PARTIAL"]
    summary: str
    artifacts: list[str] = []
    prs: list[PullRequest] = []
    cost_usd: float | None = None
    needs_connor: list[NeedsConnor] = []
    to_verify: list[str] = []


def load_lane(path: Path) -> Lane:
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path}: lane.yaml must be a mapping")
    return Lane.model_validate(data)


def write_lane(path: Path, lane: Lane) -> None:
    """Write a validated lane atomically; callers never overwrite an existing lane."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = lane.model_dump(by_alias=True, exclude_none=True, mode="json")
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False))
    tmp.replace(path)


def parse_result(text: str) -> LaneResult:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("RESULT.yaml must be a mapping")
    return LaneResult.model_validate(data)
