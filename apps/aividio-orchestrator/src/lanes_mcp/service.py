"""LaneService: the operations behind the MCP tools (spec 4.3). Every launch passes the guard rails first."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from lanes_mcp.adapters.base import Adapter
from lanes_mcp.backlog import TodoistLabels, approval_for
from lanes_mcp.config import Config
from lanes_mcp.guards import (
    Refused,
    check_brain_budget,
    check_budget,
    check_deploy,
    check_lane,
    check_litigation,
)
from lanes_mcp.kanban import Kanban
from lanes_mcp.schemas import Lane, load_lane, parse_result, write_lane
from lanes_mcp.store import Store
from lanes_mcp.usage import UsageSource


class LaneService:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        kanban: Kanban,
        adapters: dict[str, Adapter],
        runner=None,
        usage: UsageSource | None = None,
        todoist: TodoistLabels | None = None,
    ) -> None:
        self.cfg, self.store, self.kanban, self.adapters, self.runner = cfg, store, kanban, adapters, runner
        self.usage = usage
        self.todoist = todoist

    def load(self, lane_id: str) -> Lane:
        return load_lane(self.cfg.lanes_root / lane_id / "lane.yaml")

    def create(self, draft: dict | str, *, today: date | None = None) -> dict:
        """Write a lane from an approved backlog item with status `ready`; never start it (spec 4.3, 5.5).

        Approval is read here from the configured backlog file or the Todoist task's labels,
        never taken from the caller or the draft.
        """
        data = yaml.safe_load(draft) if isinstance(draft, str) else dict(draft)
        if not isinstance(data, dict):
            raise ValueError("lane draft must be a mapping")
        lane = Lane.model_validate(data)

        path = self.cfg.lanes_root / lane.id / "lane.yaml"
        if path.exists():
            raise Refused(f"lane {lane.id} already exists at {path}")

        check_litigation(lane.id, lane.goal, lane.source, lane.workdir, lane.command, lane.host)
        check_deploy(lane, None, self.cfg.deploy_patterns)

        today = today or datetime.now(UTC).date()
        labels = self._todoist_labels(lane.source)
        approved = approval_for(lane.source, self._backlog_text(lane.source), labels=labels, today=today)
        if approved is None:
            return {
                "created": False,
                "lane": lane.id,
                "needs_connor": self._approval_request(lane, today),
                "reason": "not approved",
            }

        lane = lane.model_copy(update={"approved": approved})
        write_lane(path, lane)
        task_id = self.kanban.ensure(lane)
        status = self.kanban.get(task_id).get("status", "ready")
        return {
            "created": True,
            "lane": lane.id,
            "task_id": task_id,
            "status": status,
            "approved": approved.isoformat(),
        }

    def _backlog_text(self, source: str) -> str | None:
        """Text of the configured backlog that `source` (`path#anchor`) names, or None."""
        name = source.partition("#")[0]
        if not name or name.startswith("todoist:"):
            return None
        for backlog in self.cfg.backlogs:
            posix = Path(backlog).as_posix()
            if posix == name or posix.endswith("/" + name.lstrip("/")):
                return Path(backlog).read_text() if Path(backlog).exists() else None
        return None

    def _todoist_labels(self, source: str) -> list[str] | None:
        if not source.startswith("todoist:") or self.todoist is None:
            return None
        return self.todoist.labels(source.removeprefix("todoist:"))

    def _approval_request(self, lane: Lane, today: date) -> int:
        question = f"Approve lane {lane.id} from {lane.source} (no approval marker)"
        if lane.source.startswith("todoist:") and self.todoist is None:
            question += "; lanes-mcp has no Todoist reader (todoist_bin unset in orchestrator.yaml)"
            how = f"add the item to a configured backlog with [approved {today.isoformat()}]"
        elif lane.source.startswith("todoist:"):
            how = f"add the label `approved` to Todoist task {lane.source.removeprefix('todoist:')}"
        else:
            how = (
                f"add [approved {today.isoformat()}] to {lane.source} (a backlog listed in orchestrator.yaml)"
            )
        for item in self.store.needs_connor_list():
            if item["lane_id"] == lane.id and item["question"] == question:
                return int(item["id"])
        return self.store.needs_connor_add(question, how, lane_id=lane.id)

    def _adapter(self, lane: Lane) -> Adapter:
        if lane.runtime not in self.adapters:
            raise Refused(f"runtime {lane.runtime!r} has no adapter yet")
        return self.adapters[lane.runtime]

    def _prompt_text(self, lane: Lane) -> str | None:
        if not lane.prompt_file:
            return None
        return (self.cfg.lanes_root / lane.id / lane.prompt_file).read_text()

    def _live_only(self, action: str) -> None:
        if self.cfg.mode != "live":
            raise Refused(f"shadow mode: {action} is off until 6 clean shadow ticks (spec 7.3)")

    def launch(self, lane_id: str) -> dict:
        self._live_only("launch")
        lane = self.load(lane_id)
        check_lane(
            lane,
            self._prompt_text(lane),
            deploy_patterns=self.cfg.deploy_patterns,
            pause_file=self.cfg.pause_file,
        )
        check_budget(self.store, lane, self.cfg.runtime_caps_usd)
        adapter = self._adapter(lane)
        active = self.store.active_handle(lane.id)
        if active and adapter.alive(active[1]):
            raise Refused(f"lane {lane.id} is already running ({active[1].ref})")
        attempt = self.store.attempts(lane.id) + 1
        if attempt > lane.max_retries + 1:
            raise Refused(f"lane {lane.id}: no retries left ({attempt - 1} attempts)")
        task_id = self.kanban.ensure(lane)
        task = self.kanban.get(task_id)
        if task.get("status") == "blocked":
            self.kanban.unblock(task_id)
        handle = adapter.start(lane, attempt)
        self.store.record_start(lane.id, task_id, handle)
        if task.get("status") != "running":
            self.kanban.claim(task_id, ttl=1800)
        self.kanban.comment(task_id, f"launched attempt {attempt} on {handle.runtime}:{handle.ref}")
        return {
            "lane": lane.id,
            "task_id": task_id,
            "attempt": attempt,
            "runtime": handle.runtime,
            "ref": handle.ref,
        }

    def status(self, lane_id: str) -> dict:
        lane = self.load(lane_id)
        adapter = self._adapter(lane)
        active = self.store.active_handle(lane.id)
        alive = bool(active and adapter.alive(active[1]))
        hb = adapter.mtime(lane, lane.heartbeat_file)
        res = self._read_result(lane, adapter)
        return {
            "lane": lane.id,
            "runtime": lane.runtime,
            "task_id": self.store.task_id(lane.id),
            "attempts": self.store.attempts(lane.id),
            "ref": active[1].ref if active else None,
            "alive": alive,
            "heartbeat_age_s": round(time.time() - hb) if hb else None,
            "result": res.get("result"),
            "result_error": res.get("error"),
            "done": res["done"],
            "logs": adapter.logs(active[1], 10) if active else "",
        }

    def _read_result(self, lane: Lane, adapter: Adapter) -> dict:
        text = adapter.read(lane, lane.result_file)
        if text is None:
            return {"done": False, "result": None}
        try:
            r = parse_result(text)
        except (ValidationError, ValueError) as e:
            return {"done": False, "result": None, "error": f"invalid RESULT.yaml: {str(e)[:300]}"}
        return {"done": r.status in lane.done_when.result_status_in, "result": r.model_dump(by_alias=True)}

    def result(self, lane_id: str) -> dict:
        lane = self.load(lane_id)
        res = self._read_result(lane, self._adapter(lane))
        task_id = self.store.task_id(lane.id)
        if res["done"] and task_id:
            self.kanban.complete(task_id, f"{res['result']['status']}: {res['result']['summary']}")
            self.store.close_handle(lane.id)
            for item in res["result"]["needs_connor"]:
                self.store.needs_connor_add(item["question"], item["exact_command"], lane_id=lane.id)
            if res["result"]["cost_usd"]:
                self.store.add_spend(lane.id, lane.runtime, float(res["result"]["cost_usd"]))
        return {"lane": lane.id, **res}

    def relaunch(self, lane_id: str, reason: str) -> dict:
        self._live_only("relaunch")
        st = self.status(lane_id)
        if st["alive"]:
            raise Refused(f"lane {lane_id} is still alive; not relaunching")
        if st["done"]:
            raise Refused(f"lane {lane_id} is done; not relaunching")
        lane = self.load(lane_id)
        if st["attempts"] >= lane.max_retries + 1:
            raise Refused(f"lane {lane_id}: no retries left ({st['attempts']} attempts)")
        self.store.close_handle(lane_id)
        if st["task_id"]:
            self.kanban.comment(st["task_id"], f"relaunch: {reason}")
        return self.launch(lane_id)

    def list(self) -> list[dict]:
        check_brain_budget(self.store, self.cfg.runtime_caps_usd)  # first call of every tick
        out = []
        for p in sorted(self.cfg.lanes_root.glob("*/lane.yaml")):
            try:
                lane = load_lane(p)
            except (ValidationError, ValueError) as e:
                out.append({"lane": p.parent.name, "error": str(e)[:200]})
                continue
            active = self.store.active_handle(lane.id)
            out.append(
                {
                    "lane": lane.id,
                    "runtime": lane.runtime,
                    "approved": str(lane.approved) if lane.approved else None,
                    "attempts": self.store.attempts(lane.id),
                    "ref": active[1].ref if active else None,
                    "spent_month_usd": self.store.month_to_date(lane_id=lane.id),
                }
            )
        return out

    def budget(self) -> dict:
        return {
            rt: {"spent": self.store.month_to_date(runtime=rt), "cap": cap}
            for rt, cap in self.cfg.runtime_caps_usd.items()
        }

    def needs_connor_add(
        self, question: str, exact_command: str | None = None, lane_id: str | None = None
    ) -> int:
        return self.store.needs_connor_add(question, exact_command, lane_id)

    def needs_connor_list(self) -> list[dict]:
        return self.store.needs_connor_list()

    def needs_connor_notify(self) -> dict:
        items = self.store.needs_connor_unnotified()
        if not self.cfg.notify_target or self.runner is None:
            return {"sent": 0, "pending": len(items), "reason": "no notify_target"}
        batch = items[:5]
        if not batch:
            return {"sent": 0, "pending": 0}
        lines = ["AIVIDIO orchestrator needs you:"]
        for i in batch:
            lane = f"[{i['lane_id']}] " if i["lane_id"] else ""
            cmd = f"\n   -> {i['exact_command']}" if i["exact_command"] else ""
            lines.append(f"{i['id']}. {lane}{i['question']}{cmd}")
        r = self.runner.run(
            [self.cfg.hermes_bin, "send", "--to", self.cfg.notify_target, "--quiet", "\n".join(lines)],
            timeout=60,
        )
        if r.code != 0:
            return {"sent": 0, "pending": len(items), "error": (r.stderr or r.stdout).strip()[:300]}
        self.store.needs_connor_mark_notified([i["id"] for i in batch])
        return {"sent": len(batch), "pending": len(items) - len(batch)}

    def tick_record(self, line: str) -> dict:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        one = " ".join(line.split())[:500]
        cost = None
        if self.usage is not None:
            total = self.usage.total_usd()
            if total is None:
                one += " cost=unknown"
            else:
                cost = self.store.brain_reading(total)
                one += f" cost=${cost:.4f} brain_mtd=${self.store.month_to_date(runtime='brain'):.4f}"
        self.cfg.tick_log.parent.mkdir(parents=True, exist_ok=True)
        with self.cfg.tick_log.open("a") as f:
            f.write(f"{ts} [{self.cfg.mode}] {one}\n")
        return {"logged": True, "ts": ts, "cost_usd": cost}
