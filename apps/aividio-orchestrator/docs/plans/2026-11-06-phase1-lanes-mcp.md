# Phase 1 — lanes-mcp Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `lanes-mcp`, the tool layer the Hermes orchestrator calls: lane/result schemas, code-enforced guard rails, a SQLite state store, a Hermes-kanban client, the `vps` runtime adapter, a lane service, and an MCP server — proven by a live smoke lane on hermes-1.

**Architecture:** Pure-Python package under `src/lanes_mcp/`. Every external call (ssh, systemctl, `hermes kanban`) goes through one `Runner` interface, so all logic is unit-tested with a `FakeRunner`. `LaneService` composes schemas + guards + store + kanban + adapters; `server.py` exposes it as MCP tools with FastMCP.

**Tech Stack:** Python 3.12, uv, pydantic 2, PyYAML, `mcp` (FastMCP), pytest, ruff.

**Spec:** `docs/specs/2026-11-05-orchestrator-design.md` (sections 4.2–4.6, 6, 9, 10 step 1).

**Verified facts this plan relies on** (probed 2026-11-06 against Hermes Agent v0.22.7 in a throwaway `HERMES_HOME`):
- `hermes kanban create TITLE --body B --idempotency-key K --completion-contract local-only --max-runtime S --max-retries N --json` prints the task JSON (`id` like `t_d8bb529a`, `status` `ready`). A second create with the same key returns the same `id`.
- `completion-contract` accepts only `local-only`, `OWNER/REPO`, or a GitHub PR URL.
- Unassigned tasks stay `ready` (no gateway dispatch). `hermes kanban claim ID --ttl S` → `running`.
- `heartbeat ID --note N` works only while `running`. `block ID --kind needs_input REASON...`, `unblock ID` (→ `ready`), `complete ID --summary S`, `comment ID TEXT...`.
- `list --json` → JSON array of task objects; `show ID --json` → `{"task": {...}, "comments": [...], "events": [...], ...}`.
- `edit --metadata` requires `--result`, so handles live in our own SQLite, not kanban.

---

## File structure

| File | Responsibility |
|---|---|
| `pyproject.toml` | package, deps, entry point `lanes-mcp` |
| `src/lanes_mcp/__init__.py` | version |
| `src/lanes_mcp/schemas.py` | `Lane`, `LaneResult`, `load_lane`, `parse_result` |
| `src/lanes_mcp/guards.py` | `Refused`, litigation / deploy / approval / pause / budget checks, `RULES_TEXT` |
| `src/lanes_mcp/runner.py` | `RunResult`, `Runner` protocol, `SubprocessRunner` |
| `src/lanes_mcp/store.py` | SQLite: handles, spend ledger, needs_connor queue |
| `src/lanes_mcp/kanban.py` | `Kanban` client over the `hermes kanban` CLI |
| `src/lanes_mcp/adapters/base.py` | `Handle`, `Adapter` protocol, `AdapterError` |
| `src/lanes_mcp/adapters/vps.py` | `VpsAdapter` (systemd-run over ssh or local) |
| `src/lanes_mcp/config.py` | `Config`, `load_config` |
| `src/lanes_mcp/service.py` | `LaneService`: list / launch / status / relaunch / result / budget / needs_connor |
| `src/lanes_mcp/server.py` | FastMCP tools + `main()` |
| `tests/fakes.py` | `FakeRunner` |
| `tests/test_*.py` | one test file per module |
| `examples/smoke-sleep/lane.yaml` | live smoke lane for hermes-1 |

---

### Task 1: Scaffold

**Files:**
- Create: `pyproject.toml`, `src/lanes_mcp/__init__.py`, `src/lanes_mcp/adapters/__init__.py`, `tests/__init__.py`, `.gitignore`

- [ ] **Step 1: Write `pyproject.toml`**

```toml
[project]
name = "lanes-mcp"
version = "0.1.0"
description = "Tool layer for the AIVIDIO Hermes orchestrator: lanes, guard rails, runtime adapters"
requires-python = ">=3.12"
dependencies = ["pydantic>=2.7", "pyyaml>=6", "mcp>=1.2"]

[project.scripts]
lanes-mcp = "lanes_mcp.server:main"

[dependency-groups]
dev = ["pytest>=8", "ruff>=0.6"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/lanes_mcp"]

[tool.ruff]
line-length = 110
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B"]

[tool.pytest.ini_options]
testpaths = ["tests"]
```

- [ ] **Step 2: Write package files**

`src/lanes_mcp/__init__.py`:
```python
__version__ = "0.1.0"
```
`src/lanes_mcp/adapters/__init__.py` and `tests/__init__.py`: empty files.

`.gitignore`:
```
.venv/
__pycache__/
*.pyc
.pytest_cache/
.ruff_cache/
*.db
*.env
```

- [ ] **Step 3: Install and check**

Run: `uv sync && uv run python -c "import lanes_mcp; print(lanes_mcp.__version__)"`
Expected: `0.1.0`

- [ ] **Step 4: Commit**

```bash
git add pyproject.toml uv.lock src tests .gitignore
git commit -m "chore: scaffold lanes-mcp package"
```

---

### Task 2: Runner + FakeRunner

**Files:**
- Create: `src/lanes_mcp/runner.py`, `tests/fakes.py`, `tests/test_runner.py`

- [ ] **Step 1: Write the failing test** — `tests/test_runner.py`

```python
from lanes_mcp.runner import SubprocessRunner


def test_subprocess_runner_captures_output():
    r = SubprocessRunner().run(["sh", "-c", "echo hi; echo err >&2; exit 3"])
    assert (r.code, r.stdout.strip(), r.stderr.strip()) == (3, "hi", "err")


def test_subprocess_runner_timeout_returns_124():
    r = SubprocessRunner().run(["sleep", "5"], timeout=0.2)
    assert r.code == 124
    assert "timeout" in r.stderr
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/test_runner.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.runner'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/runner.py`

```python
"""The single door for every external command (ssh, systemctl, hermes). Tests replace it with FakeRunner."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RunResult:
    code: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def run(self, argv: list[str], timeout: float = 60) -> RunResult: ...


class SubprocessRunner:
    def run(self, argv: list[str], timeout: float = 60) -> RunResult:
        try:
            p = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
            )
        except subprocess.TimeoutExpired:
            return RunResult(124, "", f"timeout after {timeout}s")
        return RunResult(p.returncode, p.stdout, p.stderr)
```

- [ ] **Step 4: Write `tests/fakes.py`** (used by later tasks)

```python
from __future__ import annotations

from lanes_mcp.runner import RunResult


class FakeRunner:
    """Records every argv. Replies come from rules: (substring of the joined argv, RunResult), first match wins."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rules: list[tuple[str, RunResult]] = []

    def on(self, needle: str, code: int = 0, stdout: str = "", stderr: str = "") -> FakeRunner:
        self.rules.insert(0, (needle, RunResult(code, stdout, stderr)))
        return self

    def run(self, argv: list[str], timeout: float = 60) -> RunResult:
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for needle, result in self.rules:
            if needle in joined:
                return result
        return RunResult(0, "", "")

    def joined(self) -> list[str]:
        return [" ".join(c) for c in self.calls]
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_runner.py -v`
Expected: 2 passed

- [ ] **Step 6: Commit**

```bash
git add src/lanes_mcp/runner.py tests/fakes.py tests/test_runner.py
git commit -m "feat: add Runner interface and FakeRunner"
```

---

### Task 3: Schemas

**Files:**
- Create: `src/lanes_mcp/schemas.py`, `tests/test_schemas.py`

- [ ] **Step 1: Write the failing tests** — `tests/test_schemas.py`

```python
import pytest
from pydantic import ValidationError

from lanes_mcp.schemas import load_lane, parse_result

LANE = """\
schema: aividio.lane/v1
id: smoke-sleep
goal: prove the vps adapter
source: connor
approved: 2026-11-06
runtime: vps
host: local
workdir: /tmp/smoke-sleep
command: sleep 30
"""


def test_load_lane_defaults(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE)
    lane = load_lane(p)
    assert lane.id == "smoke-sleep"
    assert lane.max_retries == 2
    assert lane.done_when.result_status_in == ["LIVE", "STOP"]
    assert lane.result_file == "RESULT.yaml"


def test_lane_rejects_unknown_field(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE + "surprise: 1\n")
    with pytest.raises(ValidationError):
        load_lane(p)


def test_lane_rejects_bad_id(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE.replace("id: smoke-sleep", "id: Bad_ID"))
    with pytest.raises(ValidationError):
        load_lane(p)


def test_vps_lane_needs_host_and_command(tmp_path):
    p = tmp_path / "lane.yaml"
    p.write_text(LANE.replace("host: local\n", ""))
    with pytest.raises(ValidationError, match="host"):
        load_lane(p)


def test_parse_result_ok():
    r = parse_result("schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: done\n")
    assert r.status == "LIVE"
    assert r.needs_connor == []


def test_parse_result_rejects_missing_summary():
    with pytest.raises(ValidationError):
        parse_result("schema: aividio.lane_result/v1\nstatus: LIVE\n")


def test_parse_result_rejects_non_mapping():
    with pytest.raises(ValueError, match="mapping"):
        parse_result("- just\n- a list\n")
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_schemas.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.schemas'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/schemas.py`

```python
"""Lane and lane-result contracts: aividio.lane/v1 and aividio.lane_result/v1 (spec 4.5, 4.6)."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LANE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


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
    runtime: Literal["mac", "modal", "vps"]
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
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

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


def parse_result(text: str) -> LaneResult:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("RESULT.yaml must be a mapping")
    return LaneResult.model_validate(data)
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_schemas.py -v`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add src/lanes_mcp/schemas.py tests/test_schemas.py
git commit -m "feat: add lane and lane-result schemas"
```

---

### Task 4: State store

**Files:**
- Create: `src/lanes_mcp/store.py`, `tests/test_store.py`

The `Handle` type is needed here; define it first in `adapters/base.py`.

- [ ] **Step 1: Write `src/lanes_mcp/adapters/base.py`**

```python
"""What every runtime adapter (vps now; mac, modal later) must provide."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from lanes_mcp.schemas import Lane


class AdapterError(RuntimeError):
    pass


@dataclass(frozen=True)
class Handle:
    runtime: str
    host: str | None
    ref: str  # systemd unit / pid / Modal app id
    attempt: int
    started_at: float


class Adapter(Protocol):
    def start(self, lane: Lane, attempt: int) -> Handle: ...
    def alive(self, handle: Handle) -> bool: ...
    def logs(self, handle: Handle, n: int = 20) -> str: ...
    def stop(self, handle: Handle) -> None: ...
    def read(self, lane: Lane, relpath: str) -> str | None: ...
    def mtime(self, lane: Lane, relpath: str) -> float | None: ...
```

- [ ] **Step 2: Write the failing tests** — `tests/test_store.py`

```python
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
```

- [ ] **Step 3: Run to verify failure**

Run: `uv run pytest tests/test_store.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.store'`

- [ ] **Step 4: Implement** — `src/lanes_mcp/store.py`

```python
"""lanes-mcp's own state (spec 4.2): adapter handles, spend ledger, needs_connor queue. Rows are never deleted."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from lanes_mcp.adapters.base import Handle

SCHEMA = """
create table if not exists handles (
  lane_id text not null, task_id text not null, runtime text not null, host text,
  ref text not null, attempt integer not null, started_at real not null, active integer not null default 1
);
create table if not exists spend (lane_id text not null, runtime text not null, usd real not null, ts real not null);
create table if not exists needs_connor (
  id integer primary key autoincrement, lane_id text, question text not null, exact_command text,
  created_at real not null, resolved_at real
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)

    def record_start(self, lane_id: str, task_id: str, h: Handle) -> None:
        with self.db:
            self.db.execute("update handles set active=0 where lane_id=?", (lane_id,))
            self.db.execute(
                "insert into handles values (?,?,?,?,?,?,?,1)",
                (lane_id, task_id, h.runtime, h.host, h.ref, h.attempt, h.started_at),
            )

    def active_handle(self, lane_id: str) -> tuple[str, Handle] | None:
        row = self.db.execute(
            "select * from handles where lane_id=? and active=1 order by rowid desc limit 1", (lane_id,)
        ).fetchone()
        if row is None:
            return None
        return row["task_id"], Handle(row["runtime"], row["host"], row["ref"], row["attempt"], row["started_at"])

    def close_handle(self, lane_id: str) -> None:
        with self.db:
            self.db.execute("update handles set active=0 where lane_id=?", (lane_id,))

    def attempts(self, lane_id: str) -> int:
        return self.db.execute("select count(*) from handles where lane_id=?", (lane_id,)).fetchone()[0]

    def task_id(self, lane_id: str) -> str | None:
        row = self.db.execute(
            "select task_id from handles where lane_id=? order by rowid desc limit 1", (lane_id,)
        ).fetchone()
        return row[0] if row else None

    def add_spend(self, lane_id: str, runtime: str, usd: float, ts: float | None = None) -> None:
        with self.db:
            self.db.execute("insert into spend values (?,?,?,?)", (lane_id, runtime, usd, ts or time.time()))

    def month_to_date(
        self, *, runtime: str | None = None, lane_id: str | None = None, now: datetime | None = None
    ) -> float:
        now = now or datetime.now(UTC)
        start = datetime(now.year, now.month, 1, tzinfo=UTC).timestamp()
        sql, args = "select coalesce(sum(usd),0) from spend where ts>=?", [start]
        if runtime:
            sql, args = sql + " and runtime=?", [*args, runtime]
        if lane_id:
            sql, args = sql + " and lane_id=?", [*args, lane_id]
        return float(self.db.execute(sql, args).fetchone()[0])

    def needs_connor_add(self, question: str, exact_command: str | None, lane_id: str | None = None) -> int:
        with self.db:
            cur = self.db.execute(
                "insert into needs_connor (lane_id, question, exact_command, created_at) values (?,?,?,?)",
                (lane_id, question, exact_command, time.time()),
            )
        return int(cur.lastrowid)

    def needs_connor_list(self) -> list[dict]:
        rows = self.db.execute("select * from needs_connor where resolved_at is null order by id").fetchall()
        return [dict(r) for r in rows]

    def needs_connor_resolve(self, item_id: int) -> None:
        with self.db:
            self.db.execute("update needs_connor set resolved_at=? where id=?", (time.time(), item_id))
```

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/test_store.py -v`
Expected: 3 passed

- [ ] **Step 6: Commit**

```bash
git add src/lanes_mcp/adapters/base.py src/lanes_mcp/store.py tests/test_store.py
git commit -m "feat: add adapter interface and SQLite state store"
```

---

### Task 5: Guard rails

**Files:**
- Create: `src/lanes_mcp/guards.py`, `tests/test_guards.py`

- [ ] **Step 1: Write the failing tests** — `tests/test_guards.py`

```python
from datetime import UTC, datetime

import pytest

from lanes_mcp.guards import (
    DEFAULT_DEPLOY_PATTERNS,
    RULES_TEXT,
    Refused,
    check_budget,
    check_lane,
    check_litigation,
)
from lanes_mcp.schemas import Lane
from lanes_mcp.store import Store


def lane(**kw):
    base = dict(
        schema="aividio.lane/v1", id="x", goal="g", source="connor", approved="2026-11-06",
        runtime="vps", host="local", workdir="/tmp/x", command="echo hi",
    )
    base.update(kw)
    return Lane.model_validate(base)


@pytest.mark.parametrize("text", ["QuickLotz intake", "quickbidz", "BuyLotz", "ssh hetznerQL", "qbidz"])
def test_litigation_terms_refused(text):
    with pytest.raises(Refused, match="litigation"):
        check_litigation("ok", text)


def test_rules_text_itself_would_be_refused():
    # The orchestrator appends RULES_TEXT after the check; prompt files must never carry it.
    with pytest.raises(Refused):
        check_litigation(RULES_TEXT)


def test_clean_lane_passes(tmp_path):
    check_lane(lane(), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "PAUSE")


def test_unapproved_lane_refused(tmp_path):
    with pytest.raises(Refused, match="approved"):
        check_lane(lane(approved=None), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "P")


def test_pause_file_refuses(tmp_path):
    (tmp_path / "PAUSE").touch()
    with pytest.raises(Refused, match="paused"):
        check_lane(lane(), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "PAUSE")


def test_deploy_command_needs_rule(tmp_path):
    with pytest.raises(Refused, match="deploy_rule"):
        check_lane(
            lane(command="scripts/release.sh 0.6.0"), None,
            deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "P",
        )
    check_lane(
        lane(command="scripts/release.sh 0.6.0", deploy_rule="DEC-0008"), None,
        deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "P",
    )


def test_deploy_in_prompt_text_needs_rule(tmp_path):
    with pytest.raises(Refused):
        check_lane(lane(), "then run vs-deploy.sh", deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "P")


def test_budget_lane_cap_and_runtime_cap(tmp_path):
    s = Store(tmp_path / "s.db")
    now = datetime(2026, 11, 20, tzinfo=UTC)
    s.add_spend("x", "vps", 19.0, ts=now.timestamp())
    check_budget(s, lane(budget_usd_month=20), {"vps": 100}, now=now)
    s.add_spend("x", "vps", 1.0, ts=now.timestamp())
    with pytest.raises(Refused, match="lane budget"):
        check_budget(s, lane(budget_usd_month=20), {"vps": 100}, now=now)
    with pytest.raises(Refused, match="runtime budget"):
        check_budget(s, lane(id="y", budget_usd_month=50), {"vps": 20}, now=now)
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_guards.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.guards'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/guards.py`

```python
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


def check_budget(store: Store, lane: Lane, runtime_caps: dict[str, float], now: datetime | None = None) -> None:
    spent_lane = store.month_to_date(lane_id=lane.id, now=now)
    if spent_lane >= lane.budget_usd_month:
        raise Refused(f"lane budget reached: ${spent_lane:.2f} of ${lane.budget_usd_month:.2f} this month")
    cap = runtime_caps.get(lane.runtime)
    if cap is not None:
        spent_rt = store.month_to_date(runtime=lane.runtime, now=now)
        if spent_rt >= cap:
            raise Refused(f"runtime budget reached for {lane.runtime}: ${spent_rt:.2f} of ${cap:.2f}")
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_guards.py -v`
Expected: 12 passed

- [ ] **Step 5: Commit**

```bash
git add src/lanes_mcp/guards.py tests/test_guards.py
git commit -m "feat: add code-enforced guard rails"
```

---

### Task 6: Kanban client

**Files:**
- Create: `src/lanes_mcp/kanban.py`, `tests/test_kanban.py`

- [ ] **Step 1: Write the failing tests** — `tests/test_kanban.py`

```python
import json

import pytest

from lanes_mcp.kanban import Kanban, KanbanError
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner

LANE = Lane.model_validate(dict(
    schema="aividio.lane/v1", id="smoke", goal="g", source="connor", approved="2026-11-06",
    runtime="vps", host="local", workdir="/tmp/s", command="sleep 1", max_runtime_h=1, max_retries=2,
))


def test_ensure_creates_with_idempotency_key():
    r = FakeRunner().on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    assert Kanban(r).ensure(LANE) == "t_1"
    argv = r.calls[0]
    assert argv[:3] == ["hermes", "kanban", "create"]
    assert argv[argv.index("--idempotency-key") + 1] == "smoke"
    assert argv[argv.index("--completion-contract") + 1] == "local-only"
    assert argv[argv.index("--max-runtime") + 1] == "3600"
    assert "--assignee" not in argv


def test_board_flag_goes_before_subcommand():
    r = FakeRunner().on("kanban", stdout="[]")
    Kanban(r, board="lanes").list()
    assert r.calls[0][:4] == ["hermes", "kanban", "--board", "lanes"]


def test_claim_comment_block_complete_argv():
    r = FakeRunner()
    k = Kanban(r)
    k.claim("t_1", ttl=1800)
    k.comment("t_1", "hello there")
    k.block("t_1", "mac unreachable")
    k.unblock("t_1")
    k.complete("t_1", "LIVE: done")
    k.heartbeat("t_1", "alive")
    assert r.joined() == [
        "hermes kanban claim --ttl 1800 t_1",
        "hermes kanban comment t_1 hello there",
        "hermes kanban block --kind needs_input t_1 mac unreachable",
        "hermes kanban unblock t_1",
        "hermes kanban complete --summary LIVE: done t_1",
        "hermes kanban heartbeat --note alive t_1",
    ]


def test_get_returns_task():
    r = FakeRunner().on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "running"}}))
    assert Kanban(r).get("t_1")["status"] == "running"


def test_error_raises():
    r = FakeRunner().on("kanban claim", code=1, stderr="no such task")
    with pytest.raises(KanbanError, match="no such task"):
        Kanban(r).claim("t_9")
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_kanban.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.kanban'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/kanban.py`

```python
"""Hermes kanban board as the visible lane lifecycle (spec 4.2). Tasks are left unassigned so the gateway never
dispatches them to a Hermes worker: lanes-mcp runs lanes itself."""

from __future__ import annotations

import json

from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane


class KanbanError(RuntimeError):
    pass


class Kanban:
    def __init__(self, runner: Runner, hermes: str = "hermes", board: str | None = None) -> None:
        self.runner, self.hermes, self.board = runner, hermes, board

    def _run(self, *args: str) -> str:
        argv = [self.hermes, "kanban"]
        if self.board:
            argv += ["--board", self.board]
        r = self.runner.run([*argv, *args], timeout=60)
        if r.code != 0:
            raise KanbanError(f"hermes kanban {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    def ensure(self, lane: Lane) -> str:
        out = self._run(
            "create", lane.id,
            "--body", f"{lane.goal}\nlane: {lane.id}/lane.yaml · runtime {lane.runtime}",
            "--idempotency-key", lane.id,
            "--completion-contract", "local-only",
            "--max-runtime", str(int(lane.max_runtime_h * 3600)),
            "--max-retries", str(lane.max_retries),
            "--json",
        )
        return json.loads(out)["id"]

    def list(self, status: str | None = None) -> list[dict]:
        args = ["list", "--json"] + (["--status", status] if status else [])
        return json.loads(self._run(*args) or "[]")

    def get(self, task_id: str) -> dict:
        return json.loads(self._run("show", "--json", task_id))["task"]

    def claim(self, task_id: str, ttl: int = 1800) -> None:
        self._run("claim", "--ttl", str(ttl), task_id)

    def heartbeat(self, task_id: str, note: str) -> None:
        self._run("heartbeat", "--note", note, task_id)

    def comment(self, task_id: str, text: str) -> None:
        self._run("comment", task_id, *text.split(" "))

    def block(self, task_id: str, reason: str, kind: str = "needs_input") -> None:
        self._run("block", "--kind", kind, task_id, *reason.split(" "))

    def unblock(self, task_id: str) -> None:
        self._run("unblock", task_id)

    def complete(self, task_id: str, summary: str) -> None:
        self._run("complete", "--summary", summary, task_id)
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_kanban.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add src/lanes_mcp/kanban.py tests/test_kanban.py
git commit -m "feat: add Hermes kanban client"
```

---

### Task 7: VPS adapter

**Files:**
- Create: `src/lanes_mcp/adapters/vps.py`, `tests/test_vps.py`

- [ ] **Step 1: Write the failing tests** — `tests/test_vps.py`

```python
import shlex

import pytest

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner


def lane(host="hermes-1"):
    return Lane.model_validate(dict(
        schema="aividio.lane/v1", id="smoke", goal="g", source="connor", approved="2026-11-06",
        runtime="vps", host=host, workdir="/srv/lanes/smoke", command="sleep 30 && echo done", max_runtime_h=1,
    ))


def test_start_over_ssh_uses_systemd_run():
    r = FakeRunner()
    a = VpsAdapter(r, ssh_targets={"hermes-1": "HetznerVS-Hermes-1"}, scope="system")
    h = a.start(lane(), attempt=2)
    assert h == Handle("vps", "hermes-1", "lane-smoke-2", 2, h.started_at)
    argv = r.calls[0]
    assert argv[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert argv[5] == "HetznerVS-Hermes-1"
    remote = shlex.split(argv[6])
    assert remote[:3] == ["systemd-run", "--unit", "lane-smoke-2"]
    assert "--property=RuntimeMaxSec=3600" in remote
    assert "--working-directory=/srv/lanes/smoke" in remote
    assert remote[-3:] == ["bash", "-lc", "sleep 30 && echo done"]


def test_local_host_runs_without_ssh_and_user_scope():
    r = FakeRunner()
    VpsAdapter(r, ssh_targets={"local": "local"}, scope="user").start(lane("local"), attempt=1)
    assert r.calls[0][:3] == ["systemd-run", "--user", "--unit"]


def test_start_failure_raises():
    r = FakeRunner().on("systemd-run", code=1, stderr="Failed to start transient service")
    with pytest.raises(AdapterError, match="transient"):
        VpsAdapter(r, ssh_targets={"local": "local"}).start(lane("local"), attempt=1)


@pytest.mark.parametrize("state,alive", [("active", True), ("activating", True), ("inactive", False), ("", False)])
def test_alive(state, alive):
    r = FakeRunner().on("is-active", code=0 if alive else 3, stdout=state + "\n")
    a = VpsAdapter(r, ssh_targets={"local": "local"}, scope="system")
    assert a.alive(Handle("vps", "local", "lane-smoke-1", 1, 0.0)) is alive


def test_read_and_mtime():
    r = FakeRunner().on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout="status: LIVE\n").on("stat -c %Y", stdout="1700\n")
    a = VpsAdapter(r, ssh_targets={"hermes-1": "h1"}, scope="system")
    assert a.read(lane(), "RESULT.yaml") == "status: LIVE\n"
    assert a.mtime(lane(), "heartbeat") == 1700.0


def test_read_missing_returns_none():
    r = FakeRunner().on("cat --", code=1, stderr="No such file")
    assert VpsAdapter(r, ssh_targets={"hermes-1": "h1"}).read(lane(), "RESULT.yaml") is None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_vps.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.adapters.vps'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/adapters/vps.py`

```python
"""vps runtime (spec 4.4): a lane is a transient systemd unit, started over ssh, or locally when the
orchestrator runs on the same host (ssh target "local")."""

from __future__ import annotations

import shlex
import time

from lanes_mcp.adapters.base import AdapterError, Handle
from lanes_mcp.runner import Runner
from lanes_mcp.schemas import Lane


class VpsAdapter:
    def __init__(self, runner: Runner, ssh_targets: dict[str, str], scope: str = "user") -> None:
        self.runner, self.ssh_targets, self.scope = runner, ssh_targets, scope

    def _argv(self, host: str | None, remote: list[str]) -> list[str]:
        target = self.ssh_targets.get(host or "local", host or "local")
        if target == "local":
            return remote
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, shlex.join(remote)]

    def _scope(self) -> list[str]:
        return ["--user"] if self.scope == "user" else []

    def start(self, lane: Lane, attempt: int) -> Handle:
        unit = f"lane-{lane.id}-{attempt}"
        remote = [
            "systemd-run", *self._scope(), "--unit", unit, "--collect",
            f"--property=RuntimeMaxSec={int(lane.max_runtime_h * 3600)}",
            f"--working-directory={lane.workdir}",
            "bash", "-lc", lane.command or "",
        ]
        r = self.runner.run(self._argv(lane.host, remote), timeout=60)
        if r.code != 0:
            raise AdapterError(f"start {unit} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return Handle("vps", lane.host, unit, attempt, time.time())

    def alive(self, handle: Handle) -> bool:
        r = self.runner.run(self._argv(handle.host, ["systemctl", *self._scope(), "is-active", handle.ref]))
        return r.stdout.strip() in {"active", "activating"}

    def logs(self, handle: Handle, n: int = 20) -> str:
        cmd = ["journalctl", *self._scope(), "-u", handle.ref, "-n", str(n), "--no-pager", "-o", "cat"]
        return self.runner.run(self._argv(handle.host, cmd)).stdout

    def stop(self, handle: Handle) -> None:
        self.runner.run(self._argv(handle.host, ["systemctl", *self._scope(), "stop", handle.ref]))

    def read(self, lane: Lane, relpath: str) -> str | None:
        r = self.runner.run(self._argv(lane.host, ["cat", "--", f"{lane.workdir}/{relpath}"]))
        return r.stdout if r.code == 0 else None

    def mtime(self, lane: Lane, relpath: str) -> float | None:
        r = self.runner.run(self._argv(lane.host, ["stat", "-c", "%Y", "--", f"{lane.workdir}/{relpath}"]))
        try:
            return float(r.stdout.strip()) if r.code == 0 else None
        except ValueError:
            return None
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_vps.py -v`
Expected: 9 passed

- [ ] **Step 5: Commit**

```bash
git add src/lanes_mcp/adapters/vps.py tests/test_vps.py
git commit -m "feat: add vps runtime adapter (systemd-run over ssh)"
```

---

### Task 8: Config

**Files:**
- Create: `src/lanes_mcp/config.py`, `tests/test_config.py`

- [ ] **Step 1: Write the failing test** — `tests/test_config.py`

```python
from lanes_mcp.config import load_config
from lanes_mcp.guards import DEFAULT_DEPLOY_PATTERNS


def test_load_config_defaults(tmp_path):
    p = tmp_path / "orchestrator.yaml"
    p.write_text(f"lanes_root: {tmp_path}/lanes\nstate_db: {tmp_path}/state.db\n")
    c = load_config(p)
    assert c.pause_file == tmp_path / "lanes" / "PAUSE"
    assert c.deploy_patterns == DEFAULT_DEPLOY_PATTERNS
    assert c.ssh_targets == {"local": "local"}
    assert c.systemd_scope == "user"
    assert c.kanban_board is None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.config'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/config.py`

```python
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
```

- [ ] **Step 4: Run test**

Run: `uv run pytest tests/test_config.py -v`
Expected: 1 passed

- [ ] **Step 5: Commit**

```bash
git add src/lanes_mcp/config.py tests/test_config.py
git commit -m "feat: add orchestrator config"
```

---

### Task 9: Lane service

**Files:**
- Create: `src/lanes_mcp/service.py`, `tests/test_service.py`

- [ ] **Step 1: Write the failing tests** — `tests/test_service.py`

```python
import json

import pytest

from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.config import Config
from lanes_mcp.guards import Refused
from lanes_mcp.kanban import Kanban
from lanes_mcp.service import LaneService
from lanes_mcp.store import Store
from tests.fakes import FakeRunner

LANE = """\
schema: aividio.lane/v1
id: smoke
goal: prove the vps adapter
source: connor
approved: 2026-11-06
runtime: vps
host: local
workdir: /srv/lanes/smoke
command: sleep 30
max_retries: 1
"""

RESULT_OK = "schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: smoke passed\n"


@pytest.fixture
def env(tmp_path):
    (tmp_path / "lanes" / "smoke").mkdir(parents=True)
    (tmp_path / "lanes" / "smoke" / "lane.yaml").write_text(LANE)
    cfg = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", systemd_scope="system")
    r = FakeRunner()
    r.on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    r.on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "ready"}}))
    r.on("kanban list", stdout="[]")
    svc = LaneService(cfg, Store(cfg.state_db), Kanban(r), {"vps": VpsAdapter(r, cfg.ssh_targets, "system")})
    return svc, r, cfg


def test_launch_starts_unit_claims_and_comments(env):
    svc, r, _ = env
    out = svc.launch("smoke")
    assert out == {"lane": "smoke", "task_id": "t_1", "attempt": 1, "runtime": "vps", "ref": "lane-smoke-1"}
    j = r.joined()
    assert any(c.startswith("systemd-run --unit lane-smoke-1") for c in j)
    assert "hermes kanban claim --ttl 1800 t_1" in j
    assert any(c.startswith("hermes kanban comment t_1 launched attempt 1") for c in j)


def test_launch_refuses_while_alive(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", stdout="active\n")
    with pytest.raises(Refused, match="already running"):
        svc.launch("smoke")


def test_launch_refuses_when_paused(env):
    svc, _, cfg = env
    cfg.pause_file.touch()
    with pytest.raises(Refused, match="paused"):
        svc.launch("smoke")


def test_status_reports_dead_without_result(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", code=3, stdout="inactive\n").on("cat --", code=1)
    st = svc.status("smoke")
    assert st["alive"] is False and st["result"] is None and st["done"] is False


def test_result_marks_done_and_completes_task(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout=RESULT_OK)
    res = svc.result("smoke")
    assert res["done"] is True and res["result"]["status"] == "LIVE"
    assert "hermes kanban complete --summary LIVE: smoke passed t_1" in r.joined()


def test_invalid_result_is_reported_not_done(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("cat -- /srv/lanes/smoke/RESULT.yaml", stdout="status: LIVE\n")
    res = svc.result("smoke")
    assert res["done"] is False and "invalid" in res["error"]


def test_relaunch_respects_retries(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", code=3, stdout="inactive\n").on("cat --", code=1)
    assert svc.relaunch("smoke", "died")["attempt"] == 2
    with pytest.raises(Refused, match="no retries left"):
        svc.relaunch("smoke", "died again")


def test_relaunch_refuses_when_alive(env):
    svc, r, _ = env
    svc.launch("smoke")
    r.on("is-active", stdout="active\n")
    with pytest.raises(Refused, match="still alive"):
        svc.relaunch("smoke", "why")


def test_list_and_needs_connor(env):
    svc, _, _ = env
    assert [x["lane"] for x in svc.list()] == ["smoke"]
    svc.needs_connor_add("Create the Telegram bot", "open https://t.me/BotFather", lane_id=None)
    assert svc.needs_connor_list()[0]["question"] == "Create the Telegram bot"
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_service.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.service'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/service.py`

```python
"""LaneService: the operations behind the MCP tools (spec 4.3). Every launch passes the guard rails first."""

from __future__ import annotations

import time

from pydantic import ValidationError

from lanes_mcp.adapters.base import Adapter
from lanes_mcp.config import Config
from lanes_mcp.guards import Refused, check_budget, check_lane
from lanes_mcp.kanban import Kanban
from lanes_mcp.schemas import Lane, load_lane, parse_result
from lanes_mcp.store import Store


class LaneService:
    def __init__(self, cfg: Config, store: Store, kanban: Kanban, adapters: dict[str, Adapter]) -> None:
        self.cfg, self.store, self.kanban, self.adapters = cfg, store, kanban, adapters

    def load(self, lane_id: str) -> Lane:
        return load_lane(self.cfg.lanes_root / lane_id / "lane.yaml")

    def _adapter(self, lane: Lane) -> Adapter:
        if lane.runtime not in self.adapters:
            raise Refused(f"runtime {lane.runtime!r} has no adapter yet")
        return self.adapters[lane.runtime]

    def _prompt_text(self, lane: Lane) -> str | None:
        if not lane.prompt_file:
            return None
        return (self.cfg.lanes_root / lane.id / lane.prompt_file).read_text()

    def launch(self, lane_id: str) -> dict:
        lane = self.load(lane_id)
        check_lane(lane, self._prompt_text(lane), deploy_patterns=self.cfg.deploy_patterns,
                   pause_file=self.cfg.pause_file)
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
        return {"lane": lane.id, "task_id": task_id, "attempt": attempt, "runtime": handle.runtime,
                "ref": handle.ref}

    def status(self, lane_id: str) -> dict:
        lane = self.load(lane_id)
        adapter = self._adapter(lane)
        active = self.store.active_handle(lane.id)
        alive = bool(active and adapter.alive(active[1]))
        hb = adapter.mtime(lane, lane.heartbeat_file)
        res = self._read_result(lane, adapter)
        return {
            "lane": lane.id, "runtime": lane.runtime, "task_id": self.store.task_id(lane.id),
            "attempts": self.store.attempts(lane.id), "ref": active[1].ref if active else None,
            "alive": alive, "heartbeat_age_s": round(time.time() - hb) if hb else None,
            "result": res.get("result"), "result_error": res.get("error"), "done": res["done"],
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
        out = []
        for p in sorted(self.cfg.lanes_root.glob("*/lane.yaml")):
            try:
                lane = load_lane(p)
            except (ValidationError, ValueError) as e:
                out.append({"lane": p.parent.name, "error": str(e)[:200]})
                continue
            active = self.store.active_handle(lane.id)
            out.append({
                "lane": lane.id, "runtime": lane.runtime, "approved": str(lane.approved) if lane.approved else None,
                "attempts": self.store.attempts(lane.id), "ref": active[1].ref if active else None,
                "spent_month_usd": self.store.month_to_date(lane_id=lane.id),
            })
        return out

    def budget(self) -> dict:
        return {rt: {"spent": self.store.month_to_date(runtime=rt), "cap": cap}
                for rt, cap in self.cfg.runtime_caps_usd.items()}

    def needs_connor_add(self, question: str, exact_command: str | None = None, lane_id: str | None = None) -> int:
        return self.store.needs_connor_add(question, exact_command, lane_id)

    def needs_connor_list(self) -> list[dict]:
        return self.store.needs_connor_list()
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_service.py -v`
Expected: 9 passed

- [ ] **Step 5: Run the whole suite + lint**

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: all passed; ruff clean (run `uv run ruff format .` once if format check fails, then re-run)

- [ ] **Step 6: Commit**

```bash
git add src/lanes_mcp/service.py tests/test_service.py
git commit -m "feat: add LaneService (launch, status, relaunch, result)"
```

---

### Task 10: MCP server

**Files:**
- Create: `src/lanes_mcp/server.py`, `tests/test_server.py`

- [ ] **Step 1: Write the failing test** — `tests/test_server.py`

```python
import asyncio

from lanes_mcp.guards import Refused
from lanes_mcp.server import TOOL_NAMES, build_server


class FakeService:
    def list(self):
        return [{"lane": "smoke"}]

    def launch(self, lane_id):
        raise Refused("orchestrator paused (PAUSE file present)")


def test_tools_registered():
    server = build_server(FakeService())
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == set(TOOL_NAMES)


def test_refused_becomes_structured_reply():
    server = build_server(FakeService())
    out = asyncio.run(server.call_tool("lane_launch", {"lane_id": "smoke"}))
    text = str(out)
    assert "refused" in text and "paused" in text
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_server.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'lanes_mcp.server'`

- [ ] **Step 3: Implement** — `src/lanes_mcp/server.py`

```python
"""MCP tools for the Hermes orchestrator brain (spec 4.3). A guard-rail refusal is returned as data,
{"refused": reason}, so the LLM can read it and choose something else."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from lanes_mcp.guards import Refused

TOOL_NAMES = [
    "lane_list", "lane_launch", "lane_status", "lane_relaunch", "lane_result",
    "budget_check", "needs_connor_add", "needs_connor_list",
]


def _safe(fn: Callable[[], object]) -> object:
    try:
        return fn()
    except Refused as e:
        return {"refused": str(e)}


def build_server(service) -> FastMCP:
    mcp = FastMCP("lanes-mcp")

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
    def budget_check() -> object:
        """Month-to-date spend vs cap per runtime."""
        return _safe(service.budget)

    @mcp.tool()
    def needs_connor_add(question: str, exact_command: str | None = None, lane_id: str | None = None) -> object:
        """Queue one question for Connor, with the exact command or choice he must make."""
        return _safe(lambda: service.needs_connor_add(question, exact_command, lane_id))

    @mcp.tool()
    def needs_connor_list() -> object:
        """Open questions for Connor."""
        return _safe(service.needs_connor_list)

    return mcp


def main() -> None:
    from lanes_mcp.adapters.vps import VpsAdapter
    from lanes_mcp.config import load_config
    from lanes_mcp.kanban import Kanban
    from lanes_mcp.runner import SubprocessRunner
    from lanes_mcp.service import LaneService
    from lanes_mcp.store import Store

    cfg = load_config(Path(os.environ.get("LANES_MCP_CONFIG", "~/.config/lanes-mcp/orchestrator.yaml")))
    runner = SubprocessRunner()
    service = LaneService(
        cfg, Store(cfg.state_db), Kanban(runner, cfg.hermes_bin, cfg.kanban_board),
        {"vps": VpsAdapter(runner, cfg.ssh_targets, cfg.systemd_scope)},
    )
    build_server(service).run()
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_server.py -v`
Expected: 2 passed. If `call_tool` returns a different shape in the installed `mcp` version, keep the assertion on `"refused"` and `"paused"` appearing in `str(out)`; do not weaken it further.

- [ ] **Step 5: Full suite + lint, then commit**

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: all green

```bash
git add src/lanes_mcp/server.py tests/test_server.py
git commit -m "feat: expose lanes-mcp tools over MCP"
```

---

### Task 11: Live smoke on hermes-1

Precondition: the second-brain lane has written `/Volumes/ToshibaODEA/lanes/second-brain/RESULT.yaml` (spec 11). If not, stop this task and write `RESULT.yaml` with status PARTIAL and `needs_connor: []`, `to_verify: ["live smoke pending second-brain"]`.

**Files:**
- Create: `examples/smoke-sleep/lane.yaml`, `docs/SMOKE.md`

- [ ] **Step 1: Find the user and Python on hermes-1** (read-only)

Run: `ssh HetznerVS-Hermes-1 'whoami; python3 --version; command -v uv hermes; systemctl --user status >/dev/null 2>&1 && echo user-bus-ok'`
Record: user, whether `uv` and `hermes` exist, whether the user systemd bus works. If the user is `root`, use `systemd_scope: system`.

- [ ] **Step 2: Write `examples/smoke-sleep/lane.yaml`**

```yaml
schema: aividio.lane/v1
id: smoke-sleep
goal: prove lanes-mcp vps adapter end to end on hermes-1
source: connor
approved: 2026-11-06
runtime: vps
host: local
workdir: /srv/lanes/smoke-sleep
command: >-
  mkdir -p /srv/lanes/smoke-sleep && cd /srv/lanes/smoke-sleep && touch heartbeat && sleep 45 &&
  printf 'schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: smoke-sleep finished\n' > RESULT.yaml
max_runtime_h: 0.1
max_retries: 0
budget_usd_month: 1
```

- [ ] **Step 3: Install lanes-mcp on hermes-1 in a separate dir** (does not touch the second-brain profile)

Run:
```bash
rsync -a --exclude .venv --exclude .git ./ HetznerVS-Hermes-1:/opt/aividio-orchestrator/
ssh HetznerVS-Hermes-1 'cd /opt/aividio-orchestrator && uv sync && mkdir -p /srv/lanes/smoke-sleep /etc/lanes-mcp && cp examples/smoke-sleep/lane.yaml /srv/lanes/smoke-sleep/lane.yaml'
```
Write `/etc/lanes-mcp/orchestrator.yaml` on hermes-1:
```yaml
lanes_root: /srv/lanes
state_db: /var/lib/lanes-mcp/state.db
ssh_targets: {local: local}
systemd_scope: system   # or user, from Step 1
runtime_caps_usd: {vps: 10}
```
Hermes home for the orchestrator is separate: `HERMES_HOME=/var/lib/hermes-orchestrator` (create it and run `hermes kanban init` there). Never use the second-brain profile's home.

- [ ] **Step 4: Run the smoke through the service (no LLM yet)**

Run on hermes-1:
```bash
cd /opt/aividio-orchestrator && export LANES_MCP_CONFIG=/etc/lanes-mcp/orchestrator.yaml HERMES_HOME=/var/lib/hermes-orchestrator
uv run python - <<'PY'
import time
from lanes_mcp.server import main  # noqa: F401  (import check)
from lanes_mcp.adapters.vps import VpsAdapter
from lanes_mcp.config import load_config
from lanes_mcp.kanban import Kanban
from lanes_mcp.runner import SubprocessRunner
from lanes_mcp.service import LaneService
from lanes_mcp.store import Store
cfg = load_config("/etc/lanes-mcp/orchestrator.yaml"); r = SubprocessRunner()
s = LaneService(cfg, Store(cfg.state_db), Kanban(r), {"vps": VpsAdapter(r, cfg.ssh_targets, cfg.systemd_scope)})
print(s.launch("smoke-sleep")); time.sleep(5); print(s.status("smoke-sleep")["alive"])
time.sleep(60); print(s.result("smoke-sleep"))
PY
hermes kanban list --json | python3 -c "import json,sys;print([(t['title'],t['status']) for t in json.load(sys.stdin)])"
```
Expected: launch dict with `ref: lane-smoke-sleep-1`; `True`; result with `done: True`, status LIVE; kanban shows `('smoke-sleep', 'done')`.

- [ ] **Step 5: Write `docs/SMOKE.md`** with the exact commands and the actual output, then commit

```bash
git add examples docs/SMOKE.md
git commit -m "test: live smoke of the vps adapter on hermes-1"
```

---

## Later phases (outline; each gets its own plan after phase 1 is green)

- **Phase 2 — Hermes brain:** `orchestrator` Hermes profile on hermes-1 (`HERMES_HOME=/var/lib/hermes-orchestrator`), model DeepSeek V4.1 Flash via OpenRouter, `hermes mcp add lanes-mcp` (stdio, `uv run lanes-mcp`), skill `orchestrator-tick` (spec §5), Hermes cron every 10 min, shadow mode (no `lane_launch` / `lane_relaunch` allowed: a `shadow: true` config flag makes those tools return `{"refused": "shadow mode"}`), Telegram via `hermes gateway` (Connor creates the bot token file).
- **Phase 3 — modal adapter:** wraps `fanout run` from connorodea/modal-fanout once that lane is LIVE; liveness = results JSONL growth; spend from the result `cost_usd`.
- **Phase 4 — mac adapter + link:** reverse SSH from the Mac to hermes-1 via a launchd `autossh` agent (no Tailscale login needed); `mac` adapter starts `claude -p` with `ANTHROPIC_*`/`GITHUB_TOKEN` unset and `RULES_TEXT` appended; Toshiba write-concurrency cap of 4; bg mirror JSON pulled into the Mac's `.agent/SESSION_RESOURCES.json`.
- **Phase 5 — migrate:** `lane.yaml` for every running lane, import, 6 shadow ticks beside `ff-supervisor/loop.sh`, then turn launches on and stop the old loop by its recorded pid.
