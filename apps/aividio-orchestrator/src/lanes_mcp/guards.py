"""Guard rails enforced in code (spec 6). The LLM brain decides what to do; these decide whether it may."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from lanes_mcp.schemas import Lane
from lanes_mcp.store import Store

LITIGATION = re.compile(r"(?i)quicklotz|quickbidz|buylotz|qlotz|qbidz|hetznerql|hetznerqb")
DEFAULT_DEPLOY_PATTERNS = [r"release\.sh", r"vs-deploy\.sh", r"hotdeploy", r"(?<![\w-])deploy\.sh"]

# Appended to every worker prompt by the launcher AFTER check_lane, so prompt files never need to name QL/QB.
RULES_TEXT = (
    "HARD RULES (orchestrator): litigation hold - never access, ingest, send or delete anything about "
    "QuickLotz, QuickBidz, BuyLotz or the hetznerQL/hetznerQB hosts; delete nothing anywhere; never deploy "
    "unless this lane names a deploy rule; never force-push; kill only processes you started. "
    "Last step always: write RESULT.yaml (schema aividio.lane_result/v1)."
)


class Refused(Exception):
    """A guard rail said no. The message is shown to the brain and logged on the kanban task."""


def check_litigation(*texts: str | None) -> None:
    for t in texts:
        if t and (m := LITIGATION.search(t)):
            raise Refused(f"litigation hold: matched {m.group(0)!r}")


def check_deploy(lane: Lane, prompt_text: str | None, patterns: list[str]) -> None:
    if lane.deploy_rule:
        return
    hay = "\n".join(t for t in (lane.command, prompt_text) if t)
    for p in patterns:
        if re.search(p, hay):
            raise Refused(f"deploy command matching {p!r} needs deploy_rule in lane.yaml")


def check_lane(lane: Lane, prompt_text: str | None, *, deploy_patterns: list[str], pause_file: Path) -> None:
    if Path(pause_file).exists():
        raise Refused("orchestrator paused (PAUSE file present)")
    if lane.approved is None:
        raise Refused("lane not approved by Connor (approved: missing)")
    check_litigation(lane.id, lane.goal, lane.source, lane.workdir, lane.command, lane.host, prompt_text)
    check_deploy(lane, prompt_text, deploy_patterns)


def check_budget(
    store: Store, lane: Lane, runtime_caps: dict[str, float], now: datetime | None = None
) -> None:
    spent_lane = store.month_to_date(lane_id=lane.id, now=now)
    if spent_lane >= lane.budget_usd_month:
        raise Refused(f"lane budget reached: ${spent_lane:.2f} of ${lane.budget_usd_month:.2f} this month")
    cap = runtime_caps.get(lane.runtime)
    if cap is not None:
        spent_rt = store.month_to_date(runtime=lane.runtime, now=now)
        if spent_rt >= cap:
            raise Refused(f"runtime budget reached for {lane.runtime}: ${spent_rt:.2f} of ${cap:.2f}")


def check_brain_budget(store: Store, runtime_caps: dict[str, float], now: datetime | None = None) -> None:
    cap = runtime_caps.get("brain")
    if cap is None:
        return
    spent = store.month_to_date(runtime="brain", now=now)
    if spent >= cap:
        raise Refused(f"brain budget reached: ${spent:.2f} of ${cap:.2f} this month; tick refused")
