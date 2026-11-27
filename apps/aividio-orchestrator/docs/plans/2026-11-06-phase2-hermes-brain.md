# Phase 2 — Hermes brain (shadow mode) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Put the LLM brain on hermes-1: a Hermes profile home that runs the `orchestrator-tick` skill every 10 minutes through lanes-mcp, in **shadow mode** (it observes and reports, the code refuses every launch), and sends Connor's open questions to Telegram.

**Architecture:** Four small lanes-mcp changes (shadow-mode guard, Telegram notify of the needs_connor queue, a tick log, lenient RESULT.yaml), one Hermes skill file, and two systemd **user** units on hermes-1. Hermes cron jobs only fire when a scheduler serves the profile; instead of a gateway (which would also accept inbound chat turns), a user timer runs `hermes cron tick` every 2 minutes under `flock`. The Hermes job's own schedule (`every 10m`) sets the cadence. Outbound Telegram uses `hermes send`, which needs only the bot token in `$HERMES_HOME/.env` and no running gateway.

**Tech Stack:** Python 3.12, uv, pydantic 2, `mcp` (FastMCP), pytest, ruff; Hermes Agent v0.22.7 at `/opt/hermes-orchestrator`; systemd user units (linger is on for `connor`).

**Spec:** `docs/specs/2026-11-05-orchestrator-design.md` sections 4.1, 5, 6 (kill switch), 7.3 (shadow), 8, 10 step 2.

**Verified facts this plan relies on** (read from `hermes … --help` on hermes-1, v0.22.7, `HERMES_HOME=/var/lib/hermes-orchestrator`, 2026-11-06):
- `hermes cron status` → "No scheduler is serving profile 'default' — its cron jobs will NOT fire". `hermes cron tick` = "Run due jobs once and exit".
- `hermes cron create SCHEDULE [PROMPT] --name N --skill S --deliver local --failure-deliver T --workdir DIR --model M --provider P --paused --paused-reason R`. Schedule grammar: `30m`, `every 2h`, or a cron expression.
- `hermes mcp add NAME --command CMD --env KEY=VALUE ... --args ...` (`--args` must be last); `hermes mcp test NAME`.
- `hermes send [-t TARGET] [-q] [--json] [message]`; reads `$HERMES_HOME/.env` + `config.yaml`; bot-token platforms need no gateway. Target `telegram` = home channel. Env names used by the Telegram adapter: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HOME_CHANNEL`.
- `hermes pause [--reason R]` / `hermes resume` = global stop for cron dispatch.
- `$HERMES_HOME` has no `.env` yet; `hermes profile list` shows only `default` (gateway stopped).
- Model keys for `hermes config set` were NOT probed: Task 7 discovers them with `hermes config show` and records them in `docs/PLAN-DEVIATIONS.md`.

**Deviations from the spec, on purpose:**
- Spec 8 "two ticks overlap → kanban claim on a `ticks` task": replaced by `flock -n` in the timer unit (simpler, no kanban dependency). The `ticks` kanban task is deferred to phase 5.
- Spec 5.6 tick record as a kanban comment: phase 2 writes `ticks.log` via the `tick_record` tool; kanban comment deferred to phase 5.

---

## File structure

| File | Change |
|---|---|
| `src/lanes_mcp/schemas.py` | `LaneResult` ignores unknown keys |
| `src/lanes_mcp/config.py` | `mode`, `notify_target`, `tick_log` |
| `src/lanes_mcp/service.py` | shadow refusal in `launch`/`relaunch`; `needs_connor_notify`; `tick_record` |
| `src/lanes_mcp/store.py` | `notified_at` column (added in place, rows kept), `needs_connor_unnotified`, `needs_connor_mark_notified` |
| `src/lanes_mcp/server.py` | tools `needs_connor_notify`, `tick_record`; `main()` passes the runner to the service |
| `hermes/skills/orchestrator-tick/SKILL.md` | the tick recipe (spec 5, shadow subset) |
| `deploy/hermes-1/orchestrator-tick.service`, `.timer` | user units that run `hermes cron tick` |
| `tests/test_schemas.py`, `test_config.py`, `test_service.py`, `test_store.py`, `test_server.py` | new tests |
| `docs/PHASE2.md` | live install record with actual output |

---

### Task 1: LaneResult accepts extra keys

Phase 1's own RESULT.yaml has `test_count` and `smoke`; lanes-mcp rejected it (phase 1 to_verify item 5).

**Files:** Modify `src/lanes_mcp/schemas.py`; Test `tests/test_schemas.py`

- [ ] **Step 1: failing test** — append to `tests/test_schemas.py`:

```python
def test_result_ignores_unknown_keys():
    r = parse_result(
        "schema: aividio.lane_result/v1\nstatus: LIVE\nsummary: ok\ntest_count: 51\nsmoke: skipped\n"
    )
    assert r.status == "LIVE"
    assert not hasattr(r, "test_count")
```

(`parse_result` is already imported in that file; if not, add `from lanes_mcp.schemas import parse_result`.)

- [ ] **Step 2:** `uv run pytest tests/test_schemas.py -q` → FAIL (`extra_forbidden`).
- [ ] **Step 3:** in `LaneResult`, change `model_config = ConfigDict(extra="forbid", populate_by_name=True)` to `model_config = ConfigDict(extra="ignore", populate_by_name=True)`. Leave `Lane`, `NeedsConnor`, `PullRequest` strict.
- [ ] **Step 4:** `uv run pytest -q` → all pass.
- [ ] **Step 5:** commit `fix: RESULT.yaml may carry extra keys (ignored)`; push.

### Task 2: Config fields for phase 2

**Files:** Modify `src/lanes_mcp/config.py`; Test `tests/test_config.py`

- [ ] **Step 1: failing test** — append:

```python
from pathlib import Path

from lanes_mcp.config import Config


def test_phase2_defaults(tmp_path):
    c = Config(lanes_root=tmp_path / "lanes", state_db=tmp_path / "s.db")
    assert c.mode == "shadow"
    assert c.notify_target is None
    assert c.tick_log == tmp_path / "lanes" / "ticks.log"


def test_mode_live_and_notify(tmp_path):
    c = Config(lanes_root=tmp_path, state_db=tmp_path / "s.db", mode="live", notify_target="telegram")
    assert (c.mode, c.notify_target) == ("live", "telegram")
    assert isinstance(c.tick_log, Path)
```

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** add to `Config`:

```python
    mode: Literal["shadow", "live"] = "shadow"  # spec 7.3: no launches until 6 clean shadow ticks
    notify_target: str | None = None  # hermes send target, e.g. "telegram" (home channel)
    tick_log: Path | None = None
```

and in `_default_pause` (rename it `_defaults`) add:

```python
        if self.tick_log is None:
            self.tick_log = self.lanes_root / "ticks.log"
```

- [ ] **Step 4:** `uv run pytest -q` → all pass (the service does not read `mode` until Task 3).
- [ ] **Step 5:** commit `feat: config mode/notify_target/tick_log`; push.

### Task 3: Shadow mode refuses launch and relaunch (in code)

**Files:** Modify `src/lanes_mcp/service.py`, `tests/test_service.py`

- [ ] **Step 1:** in the `env` fixture of `tests/test_service.py`, build the config with `mode="live"` (the existing launch tests test live behaviour):

```python
    cfg = Config(
        lanes_root=tmp_path / "lanes", state_db=tmp_path / "state.db", systemd_scope="system", mode="live"
    )
```

- [ ] **Step 2: failing tests** — append:

```python
def test_shadow_refuses_launch(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"mode": "shadow"})
    with pytest.raises(Refused, match="shadow"):
        svc.launch("smoke")
    assert not any("systemd-run" in c for c in r.joined())


def test_shadow_refuses_relaunch(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"mode": "shadow"})
    with pytest.raises(Refused, match="shadow"):
        svc.relaunch("smoke", "dead")
```

- [ ] **Step 3:** run → FAIL.
- [ ] **Step 4:** add to `LaneService`:

```python
    def _live_only(self, action: str) -> None:
        if self.cfg.mode != "live":
            raise Refused(f"shadow mode: {action} is off until 6 clean shadow ticks (spec 7.3)")
```

Call `self._live_only("launch")` as the first line of `launch`, and `self._live_only("relaunch")` as the first line of `relaunch`.

- [ ] **Step 5:** `uv run pytest -q` → all pass.
- [ ] **Step 6:** commit `feat: shadow mode refuses launch/relaunch in code`; push.

### Task 4: needs_connor notify over Telegram

Spec 5.7: when the queue grew, send one message, at most 5 items, each with its exact command.

**Files:** Modify `src/lanes_mcp/store.py`, `src/lanes_mcp/service.py`; Test `tests/test_store.py`, `tests/test_service.py`

- [ ] **Step 1: failing store test** — append to `tests/test_store.py`:

```python
def test_notify_bookkeeping(tmp_path):
    s = Store(tmp_path / "s.db")
    a = s.needs_connor_add("top up OpenRouter", "open https://openrouter.ai/settings/credits")
    b = s.needs_connor_add("approve lane x", None)
    assert [i["id"] for i in s.needs_connor_unnotified()] == [a, b]
    s.needs_connor_mark_notified([a])
    assert [i["id"] for i in s.needs_connor_unnotified()] == [b]
    assert len(s.needs_connor_list()) == 2  # notified items stay open until resolved


def test_notified_column_added_to_old_db(tmp_path):
    import sqlite3

    p = tmp_path / "old.db"
    db = sqlite3.connect(p)
    db.execute(
        "create table needs_connor (id integer primary key autoincrement, lane_id text, question text not null,"
        " exact_command text, created_at real not null, resolved_at real)"
    )
    db.execute("insert into needs_connor (question, created_at) values ('q', 1)")
    db.commit()
    db.close()
    s = Store(p)
    assert [i["question"] for i in s.needs_connor_unnotified()] == ["q"]
```

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** in `Store.__init__`, after `executescript(SCHEMA)`:

```python
        cols = {r[1] for r in self.db.execute("pragma table_info(needs_connor)")}
        if "notified_at" not in cols:
            with self.db:
                self.db.execute("alter table needs_connor add column notified_at real")
```

and add methods:

```python
    def needs_connor_unnotified(self) -> list[dict]:
        rows = self.db.execute(
            "select * from needs_connor where resolved_at is null and notified_at is null order by id"
        ).fetchall()
        return [dict(r) for r in rows]

    def needs_connor_mark_notified(self, ids: list[int]) -> None:
        with self.db:
            self.db.executemany(
                "update needs_connor set notified_at=? where id=?", [(time.time(), i) for i in ids]
            )
```

- [ ] **Step 4: failing service tests** — append to `tests/test_service.py`:

```python
def test_notify_sends_once(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"notify_target": "telegram"})
    svc.runner = r
    for n in range(7):
        svc.needs_connor_add(f"q{n}", f"cmd{n}")
    out = svc.needs_connor_notify()
    assert out == {"sent": 5, "pending": 2}
    sends = [c for c in r.calls if "send" in c]
    assert len(sends) == 1 and sends[0][:4] == ["hermes", "send", "--to", "telegram"]
    assert "q0" in sends[0][-1] and "cmd0" in sends[0][-1] and "q5" not in sends[0][-1]
    assert svc.needs_connor_notify() == {"sent": 2, "pending": 0}
    assert svc.needs_connor_notify() == {"sent": 0, "pending": 0}


def test_notify_without_target(env):
    svc, r, cfg = env
    svc.needs_connor_add("q", None)
    assert svc.needs_connor_notify() == {"sent": 0, "pending": 1, "reason": "no notify_target"}


def test_notify_failure_keeps_items(env):
    svc, r, cfg = env
    svc.cfg = cfg.model_copy(update={"notify_target": "telegram"})
    svc.runner = r
    r.on("send --to", code=1, stderr="no token")
    svc.needs_connor_add("q", None)
    out = svc.needs_connor_notify()
    assert out["sent"] == 0 and "no token" in out["error"]
    assert len(svc.store.needs_connor_unnotified()) == 1
```

- [ ] **Step 5:** run → FAIL.
- [ ] **Step 6:** in `LaneService.__init__` add an optional runner (default `None`) and store it:

```python
    def __init__(
        self, cfg: Config, store: Store, kanban: Kanban, adapters: dict[str, Adapter], runner=None
    ) -> None:
        self.cfg, self.store, self.kanban, self.adapters, self.runner = cfg, store, kanban, adapters, runner
```

and add:

```python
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
```

Note: the test asserts `sends[0][:4] == ["hermes", "send", "--to", "telegram"]` — `hermes_bin` defaults to `"hermes"`; `--quiet` comes after the target, the message is the last argv item.

- [ ] **Step 7:** `uv run pytest -q` → all pass.
- [ ] **Step 8:** commit `feat: needs_connor_notify sends open questions via hermes send`; push.

### Task 5: tick_record

**Files:** Modify `src/lanes_mcp/service.py`; Test `tests/test_service.py`

- [ ] **Step 1: failing test:**

```python
def test_tick_record_appends(env):
    svc, r, cfg = env
    svc.tick_record("3 lanes, 0 dead, shadow")
    svc.tick_record("second\nline")
    lines = cfg.tick_log.read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("3 lanes, 0 dead, shadow") and lines[0][:4].isdigit()
    assert lines[1].endswith("second line")
```

- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** add (import `datetime, UTC` at the top of service.py):

```python
    def tick_record(self, line: str) -> dict:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        one = " ".join(line.split())[:500]
        self.cfg.tick_log.parent.mkdir(parents=True, exist_ok=True)
        with self.cfg.tick_log.open("a") as f:
            f.write(f"{ts} [{self.cfg.mode}] {one}\n")
        return {"logged": True, "ts": ts}
```

Update the test expectation if needed: the line is `"<ts> [live] 3 lanes, 0 dead, shadow"` (fixture is live); `endswith` holds.

- [ ] **Step 4:** `uv run pytest -q` → all pass.
- [ ] **Step 5:** commit `feat: tick_record writes one line per tick`; push.

### Task 6: MCP tools + main() wiring

**Files:** Modify `src/lanes_mcp/server.py`, `tests/test_server.py`

- [ ] **Step 1:** add `"needs_connor_notify"` and `"tick_record"` to `TOOL_NAMES`. `test_tools_registered` now FAILS (names differ) — run it to see the failure.
- [ ] **Step 2:** in `build_server` add:

```python
    @mcp.tool()
    def needs_connor_notify() -> object:
        """Send up to 5 not-yet-sent questions to Connor (Telegram). Call once per tick, last."""
        return _safe(service.needs_connor_notify)

    @mcp.tool()
    def tick_record(line: str) -> object:
        """Write this tick's one-line summary (lanes seen, dead, done, refused, notified)."""
        return _safe(lambda: service.tick_record(line))
```

- [ ] **Step 3:** in `main()`, pass the runner: `LaneService(cfg, Store(...), Kanban(...), {...}, runner=runner)`.
- [ ] **Step 4:** `uv run pytest -q && uv run ruff check . && uv run ruff format --check .` → green.
- [ ] **Step 5:** commit `feat: expose needs_connor_notify and tick_record as MCP tools`; push.

### Task 7: the `orchestrator-tick` skill

**Files:** Create `hermes/skills/orchestrator-tick/SKILL.md`

- [ ] **Step 1:** write exactly:

```markdown
---
name: orchestrator-tick
description: One AIVIDIO orchestrator tick. Observe every lane through the lanes MCP tools, record results, report to Connor. Runs every 10 minutes from Hermes cron.
---

# orchestrator-tick

You are one tick. Start cold: all state is in the lanes tools, never in this conversation.
The tools enforce the rules; a reply {"refused": reason} is final - note it, do not retry it.

1. Call `lane_list`.
2. For each lane that has a `ref`: call `lane_status`.
   - `done: true` -> call `lane_result`.
   - `alive: false` and not done -> call `lane_relaunch` with a one-line reason. In shadow mode this is
     refused; that is expected. Then `needs_connor_add` ONLY if no open item already names this lane
     (check `needs_connor_list` first): "lane <id> is dead, not done".
   - `heartbeat_age_s` > 1800 and alive -> note "stalled" in the tick line.
   - `result_error` set -> note it in the tick line.
3. Never call `lane_launch` for new work in this phase.
4. Call `needs_connor_notify` once.
5. Call `tick_record` once with one line:
   `lanes=<n> alive=<n> dead=<n> done=<n> stalled=<n> refused=<n> notified=<n>` plus at most 10 words.
6. Stop. Do not write files, run shell commands or edit code. Reply with the same one line.
```

- [ ] **Step 2:** commit `feat: orchestrator-tick Hermes skill (shadow)`; push.

### Task 8: systemd user units

**Files:** Create `deploy/hermes-1/orchestrator-tick.service`, `deploy/hermes-1/orchestrator-tick.timer`

- [ ] **Step 1:** `orchestrator-tick.service`:

```ini
[Unit]
Description=AIVIDIO orchestrator: run due Hermes cron jobs once (no gateway)

[Service]
Type=oneshot
Environment=HERMES_HOME=/var/lib/hermes-orchestrator
Environment=PATH=/opt/hermes-orchestrator/venv/bin:/home/connor/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/flock -n /var/lib/lanes-mcp/tick.lock /opt/hermes-orchestrator/venv/bin/hermes cron tick
TimeoutStartSec=900
```

- [ ] **Step 2:** `orchestrator-tick.timer`:

```ini
[Unit]
Description=AIVIDIO orchestrator: hermes cron tick every 2 minutes

[Timer]
OnCalendar=*:0/2
Persistent=false

[Install]
WantedBy=timers.target
```

- [ ] **Step 3:** gate: `uv run pytest -q && uv run ruff check . && uv run ruff format --check .` → green. Open PR `feat: phase 2 hermes brain (shadow)` → squash-merge. No GitHub Actions.

### Task 9: install on hermes-1 (no LLM needed)

Run from the Mac. Read-only checks first. Never print a secret. Never touch `/opt/hermes`, `/srv/vault` or the second-brain profile.

- [ ] **Step 1 (read-only):**
  `ssh HetznerVS-Hermes-1 'loginctl show-user connor -p Linger; ls -la /var/lib/hermes-orchestrator/.env 2>&1; systemctl --user list-timers --all | grep -c orchestrator-tick; cat /etc/lanes-mcp/orchestrator.yaml'`
  Expect `Linger=yes`, `.env` absent, 0 timers. If `.env` exists: STOP (do not overwrite), status PARTIAL.
- [ ] **Step 2:** from the repo at the merged `main`, sync code: `rsync -a --exclude .venv --exclude .git ./ HetznerVS-Hermes-1:/opt/aividio-orchestrator/` then `ssh HetznerVS-Hermes-1 'cd /opt/aividio-orchestrator && ~/.local/bin/uv sync --frozen --no-dev'`.
- [ ] **Step 3:** config — append (do not rewrite the file) to `/etc/lanes-mcp/orchestrator.yaml`:
  ```yaml
  mode: shadow
  notify_target: telegram
  ```
  (use `sudo tee -a` only if the file is root-owned; check owner in Step 1).
- [ ] **Step 4:** secrets, piped, never echoed, never written on the Mac:
  ```bash
  ( . ~/.config/aividio-orchestrator/telegram.env
    OR=$(zsh -c 'source ~/.zshrc >/dev/null 2>&1; printf %s "$OPENROUTER_API_KEY"')
    printf 'OPENROUTER_API_KEY=%s\nTELEGRAM_BOT_TOKEN=%s\nTELEGRAM_HOME_CHANNEL=%s\n' "$OR" "$TELEGRAM_BOT_TOKEN" "$TELEGRAM_CHAT_ID"
  ) | ssh HetznerVS-Hermes-1 'umask 077; set -o noclobber; cat > /var/lib/hermes-orchestrator/.env && wc -l < /var/lib/hermes-orchestrator/.env'
  ```
  Expect `3`. (The zsh subshell only reads one variable; the lane itself never sources `~/.zshrc`.)
- [ ] **Step 5:** Telegram test (no LLM): `ssh HetznerVS-Hermes-1 'HERMES_HOME=/var/lib/hermes-orchestrator /opt/hermes-orchestrator/venv/bin/hermes send --to telegram --json "AIVIDIO orchestrator phase 2: Telegram test from hermes-1"'` → JSON success. Record the output (no token in it) in `docs/PHASE2.md`.
- [ ] **Step 6:** MCP server: `hermes mcp add lanes --command /opt/aividio-orchestrator/.venv/bin/lanes-mcp --env LANES_MCP_CONFIG=/etc/lanes-mcp/orchestrator.yaml HERMES_HOME=/var/lib/hermes-orchestrator` (with `HERMES_HOME` exported), then `hermes mcp test lanes` → 10 tools.
- [ ] **Step 7:** skill: `rsync -a hermes/skills/orchestrator-tick HetznerVS-Hermes-1:/var/lib/hermes-orchestrator/skills/`; `hermes skills list | grep orchestrator-tick`.
- [ ] **Step 8:** model: `hermes config show` to find the model/provider keys; pick the exact DeepSeek V4.1 Flash id from `curl -s https://openrouter.ai/api/v1/models | python3 -c 'import json,sys;[print(m["id"]) for m in json.load(sys.stdin)["data"] if "deepseek" in m["id"]]'`; set provider `openrouter` + that model with `hermes config set`. Record keys + id in `docs/PLAN-DEVIATIONS.md`.
- [ ] **Step 9:** units: `ssh HetznerVS-Hermes-1 'mkdir -p ~/.config/systemd/user'`; `rsync -a deploy/hermes-1/orchestrator-tick.{service,timer} HetznerVS-Hermes-1:.config/systemd/user/`; `systemctl --user daemon-reload && systemctl --user enable --now orchestrator-tick.timer`; `systemctl --user list-timers | grep orchestrator-tick`.

### Task 10: the cron job (needs OpenRouter credit)

- [ ] **Step 1: credit check on hermes-1** (key read from `.env` inside the remote shell, never printed):
  `ssh HetznerVS-Hermes-1 'set -a; . /var/lib/hermes-orchestrator/.env; set +a; curl -s https://openrouter.ai/api/v1/credits -H "Authorization: Bearer $OPENROUTER_API_KEY" | python3 -c "import json,sys;d=json.load(sys.stdin)[\"data\"];print(round(d[\"total_credits\"]-d[\"total_usage\"],2))"'`
- [ ] **Step 2a (balance ≤ 0):** create the job paused:
  `hermes cron create "every 10m" "Run one orchestrator tick." --name orchestrator-tick --skill orchestrator-tick --deliver local --failure-deliver telegram --workdir /srv/lanes --catch-up off --paused --paused-reason "OpenRouter credit is negative"`.
  Status PARTIAL; needs_connor: top up OpenRouter, then `ssh HetznerVS-Hermes-1 'HERMES_HOME=/var/lib/hermes-orchestrator /opt/hermes-orchestrator/venv/bin/hermes cron resume <job id>'`. Also `lanes-mcp`'s queue: run `needs_connor_add` via a one-line Python call so the first live tick reports it.
- [ ] **Step 2b (balance > 0):** same command without `--paused`. Then `hermes cron run <id>` and wait in the foreground (poll every 60 s, at most 15 min) until `hermes cron runs <id>` shows a finished run. Check: `tail -1 /srv/lanes/ticks.log` has `[shadow] lanes=`; the Telegram message arrives only if the queue has items.
- [ ] **Step 3:** write `docs/PHASE2.md` (commands + actual output, no secrets), commit `docs: phase 2 live install record`, PR, squash-merge.

### Success criteria

- 51 + 11 new tests green (62); ruff clean.
- `hermes send` test message delivered to Connor's Telegram.
- `hermes mcp test lanes` lists 10 tools.
- Timer active; cron job exists (paused only if credit ≤ 0).
- With credit: one tick finished and `ticks.log` has a `[shadow]` line; no lane launched (shadow refusals only).
- Later (supervisor checks, not this lane): 6 clean shadow ticks → Connor decides `mode: live` (that is phase 5's switch).

### Kill switch

`ssh HetznerVS-Hermes-1 'HERMES_HOME=/var/lib/hermes-orchestrator /opt/hermes-orchestrator/venv/bin/hermes pause --reason stop'` or `systemctl --user stop orchestrator-tick.timer`, or `touch /srv/lanes/PAUSE`.
