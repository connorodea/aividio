# AIVIDIO Orchestrator — design

Status: approved design (Connor, 2026-11-05), spec under review
Repo: connorodea/aividio-orchestrator (private)

## 1. Problem

On 2026-11-05 about a dozen pieces of work ran at once: FilmFusion build loops, a merge orchestrator,
Mac-space jobs, faceless-scout, Spectanda, product-radar, second-brain on hermes-1, and the Modal DeepSeek
pool. Each one was a hand-written `run.sh` + `PROMPT.md` launched with `nohup`, tracked by free-text
entries in `context-checkpoint bg`, and steered by prose notes in `ff-supervisor/LOOP.md`.

That failed in three concrete ways:

- **Lost threads.** After `/clear`, a resume read the handoff list only. Hermes product-radar, second-brain
  and the Modal pool were in flight but not in the list; Connor had to name each one again.
- **No checkable "done".** Liveness checks were `kill -0 <pid>` or "file exists". A lane could die with
  nothing committed and the registry still said `active`.
- **The supervisor lives on the Mac.** The 10-minute `claude -p` tick ran on a machine at load 150–220,
  died with the session window, and spent subscription quota on routine checks.

## 2. Goal

One always-on orchestrator agent that knows every lane in flight, launches new lanes on the right compute,
detects death and relaunches, collects results, and asks Connor only for what only Connor can decide.

Authority (Connor, 2026-11-05): **run + start from backlog.** It launches, watches, relaunches and resumes
lanes, and starts NEW lanes from approved backlogs, inside budget and hard rules. It asks for new products,
spend over cap, deploys, and anything touching QuickLotz/QuickBidz.

## 3. Non-goals

- Not a code-coordination mesh. gitamesh keeps path locks and code-task claims between coding agents.
- Not a deployer. It never deploys; deploys stay with each project's own release flow.
- No web UI in v1. Visibility is the Hermes kanban CLI, the messaging gateway, and a generated bg mirror.

## 4. Architecture

```
           hermes-1 VPS (always on)
 ┌───────────────────────────────────────────────┐
 │ Hermes profile `orchestrator`                 │
 │   brain: LLM (DeepSeek V4.1 Flash default)    │
 │   cron: tick every 10 min                     │
 │   skill: orchestrator-tick (the tick recipe)  │
 │        │ MCP tool calls                       │
 │        ▼                                      │
 │ lanes-mcp  (the abstraction layer)            │
 │   guard rails (code) → runtime adapters       │
 │        │            │             │           │
 │        │      Hermes kanban board `lanes`     │
 │        │      (state: SQLite, claims, deps)   │
 └────────┼──────────────────────────────────────┘
          ├── adapter mac   → ssh Mac → claude -p (Toshiba lanes/)
          ├── adapter modal → modal-fanout pool (DeepSeek V4.1 via OpenRouter)
          └── adapter vps   → shell on hermes-1 / video-studio
```

### 4.1 Brain — Hermes profile `orchestrator`

- An LLM is the brain, inside the Hermes harness (Connor, 2026-11-05).
- Default model: DeepSeek V4.1 Flash via OpenRouter. A tick may escalate one decision to a stronger model
  with the kanban per-task model override (`hermes kanban set-model`); the escalation model is config.
- A Hermes cron job fires the `orchestrator-tick` skill every 10 minutes. State lives in the kanban board
  and lane files, never in the conversation, so a tick can start cold.
- Own profile, separate from the second-brain profile on the same VPS. Neither reads the other's memory.

### 4.2 State — Hermes kanban board `lanes`

One kanban task = one lane. Fields used:

| Kanban field | Lane meaning |
|---|---|
| title | lane id (`faceless-scout`) |
| body | path to `lane.yaml` + one-line goal |
| assignee | none (an assigned `ready` task would be dispatched to a Hermes worker by the gateway) |
| status | ready / running / blocked / done / archived |
| idempotency-key | lane id (no duplicate lanes) |
| max-runtime / max-retries | from `lane.yaml` |
| completion-contract | `local-only` (the only accepted non-GitHub value; RESULT.yaml validity is checked by lanes-mcp) |
| claim (ttl 1800 s) | lane is `running`; each tick heartbeats it |
| comments | each tick's observation, append-only |
| parent/child links | lane dependencies (`merge #148` after `gate #148`) |

Kanban task metadata can only be written together with a result, so adapter handles (unit name, pid,
Modal app id, attempt number), the spend ledger and the needs_connor queue live in lanes-mcp's own SQLite
(`state.db`). Kanban stays the visible lifecycle; `state.db` is the operational detail.

`context-checkpoint bg` becomes a generated mirror: after every tick, lanes-mcp writes each running lane as
a bg entry, so a Mac session's `context-checkpoint rehydrate` still lists everything in flight.

### 4.3 Abstraction layer — `lanes-mcp`

A Python MCP server (stdio), added to the orchestrator profile with `hermes mcp add`. Tools:

| Tool | Input | Effect |
|---|---|---|
| `lane_list` | filter | all lanes with status, runtime, age, last heartbeat, budget used |
| `lane_launch` | lane id | validate `lane.yaml`, run guard rails, start on its runtime, record handle |
| `lane_status` | lane id | adapter liveness + RESULT.yaml state + last log lines |
| `lane_relaunch` | lane id, reason | only if dead AND not done AND retries left |
| `lane_result` | lane id | parsed RESULT.yaml, schema-checked |
| `lane_create` | lane.yaml draft | write a new lane from a backlog item (status `ready`, not started) |
| `budget_check` | lane id or all | spend so far vs cap, per runtime |
| `needs_connor_add` / `_list` | item | queue a question for Connor |

The LLM decides *what*; the tools decide *whether it is allowed* and *how* it runs.

### 4.4 Runtime adapters

Each adapter implements `start(lane) -> handle`, `alive(handle) -> bool`, `logs(handle, n)`,
`stop(handle)` (only for handles it started).

| Adapter | Start | Liveness | Notes |
|---|---|---|---|
| `mac` | ssh to the Mac, `nohup claude -p … < /dev/null` with `ANTHROPIC_*` and `GITHUB_TOKEN` unset | pid + heartbeat file mtime | Mac reached over Tailscale; if the Mac is unreachable, lanes stay `blocked`, never relaunched elsewhere silently |
| `modal` | `fanout run manifest.jsonl` (modal-fanout) or `modal run` of a lane app | Modal app state + results JSONL growth | `MODAL_PROFILE=connorodea` enforced by the adapter |
| `vps` | `systemd-run --user --unit lane-<id>` on the target host | `systemctl --user is-active` | hosts: hermes-1, video-studio (read-only unless lane.yaml allows) |

### 4.5 Lane contract — `lane.yaml` (schema `aividio.lane/v1`)

```yaml
schema: aividio.lane/v1
id: faceless-scout
goal: YouTube discovery + faceless check + DeepSeek agents on Modal
owner: Connor
approved: 2026-11-05            # date Connor approved; missing = needs_connor before launch
source: lanes/ff-parity/BACKLOG.md#T4   # backlog item it came from, or "connor"
runtime: mac                    # mac | modal | vps
host: null                      # vps only (ssh alias, or "local" on the orchestrator host)
workdir: /Volumes/ToshibaODEA/repos/faceless-scout
command: null                   # shell command (required for vps lanes)
prompt_file: PROMPT.md          # for claude -p / Hermes worker lanes, relative to the lane dir
model: opus                     # worker model for this lane
deploy_rule: null               # project rule id that pre-approves deploy commands, e.g. DEC-0008
budget_usd_month: 20
max_runtime_h: 6
max_retries: 2
done_when:
  result_status_in: [LIVE, STOP]
heartbeat_file: heartbeat       # relative to workdir; lane touches it at least every 15 min
result_file: RESULT.yaml        # relative to workdir
hard_rules: [litigation_hold, no_deploy, no_delete, no_force_push]
```

### 4.6 Result contract — `RESULT.yaml` (schema `aividio.lane_result/v1`)

Required keys: `status` (LIVE | STOP | PARTIAL), `summary` (one line), `artifacts` (paths/URLs),
`prs` (numbers + merged bool), `cost_usd`, `needs_connor` (list of {question, exact_command}),
`to_verify` (list; null values allowed, never guessed). A lane is `done` only when this file validates
with status LIVE or STOP. PARTIAL means "progress saved, not done": the lane stays `running` and is
relaunched under the normal retry rule.

## 5. The tick (skill `orchestrator-tick`)

1. `lane_list`. For each running lane: `lane_status`.
2. Dead and not done → `lane_relaunch` if retries left; else mark `blocked` + `needs_connor_add`.
3. Result present → `lane_result`; valid → mark done, post summary; invalid → comment + one relaunch.
4. Heartbeat stale > 30 min but pid alive → comment "stalled"; second stale tick → stop + relaunch.
5. Free capacity (Mac load < 2× cores, budget left) → read approved backlogs, `lane_create` + `lane_launch`
   the top unblocked item. Unapproved items go to `needs_connor`.
   - Backlogs are listed in `orchestrator.yaml` (`backlogs: [path, …]`; v1: `lanes/ff-parity/BACKLOG.md`,
     the Todoist project "AIVIDIO - AI Video Automation").
   - An item is approved only if it carries an approval marker (`[approved YYYY-MM-DD]` in the file, or the
     Todoist label `approved`). No marker → `needs_connor`, never a launch.
   - Capacity also counts write load on the Toshiba disk: at most 4 `mac` lanes writing there at once
     (observed 2026-11-05: 6 concurrent git processes stalled in disk wait for minutes).
6. Post a one-line tick record as a kanban comment on a `ticks` task; write the bg mirror.
7. If `needs_connor` grew, `hermes send` one message (≤ 5 items, each with the exact command or choice).

A tick never edits code itself; code work happens inside lanes.

## 6. Guard rails (enforced in lanes-mcp code, not in prompts)

- **Litigation hold.** Prompt files and commands must not name QL/QB at all: lanes-mcp appends the standard
  hard-rule text itself, after the check. Refuse any lane, prompt, path or manifest matching
  `(?i)quicklotz|quickbidz|buylotz|qlotz|qbidz|hetznerQL|hetznerQB`. Never delete files. `stop` only
  touches handles the adapter itself started.
- **No deploy.** Refuse lane prompts that contain release/deploy commands unless `lane.yaml` names a
  project rule that pre-approves it (e.g. FilmFusion DEC-0008) — the rule id must be present.
- **Budget.** Refuse launch when month-to-date spend for that runtime ≥ cap; ledger in SQLite on hermes-1.
- **Secrets.** Adapters pass secrets by file path or Modal secret name; tools never return secret values.
- **Kill switch.** `hermes pause` stops cron dispatch; lanes-mcp also honours a `PAUSE` file.

## 7. Migration of today's lanes

1. Write `lane.yaml` for each running lane from its existing `run.sh` + `PROMPT.md` + bg entry.
2. Import them as kanban tasks with status `running` and their current pid as the handle.
3. Keep `ff-supervisor/loop.sh` running until the orchestrator has run 6 clean ticks in parallel
   (shadow mode: it observes and comments, no launches). Then stop the old loop by its recorded pid.

## 8. Failure modes

| Failure | Behaviour |
|---|---|
| Mac asleep / unreachable | `mac` lanes → `blocked: mac unreachable`; no silent move to another runtime |
| LLM returns empty / bad tool call | tick retries up to 3; then logs and exits; next tick starts cold |
| OpenRouter down | Hermes fallback provider (config); else tick skipped, one `needs_connor` after 3 skips |
| Two ticks overlap | kanban atomic claim on the `ticks` task; second tick exits |
| Lane writes no heartbeat | treated as stalled after 2 ticks (§5.4) |
| hermes-1 down | the bg mirror on the Mac still lists lanes; Mac sessions can resume by hand |

## 9. Testing

- Unit (pytest, no network): guard-rail regexes, lane.yaml + RESULT.yaml validation, budget ledger,
  each adapter with a fake transport (fake ssh / fake modal / fake systemctl).
- Contract: a recorded tick transcript replayed against lanes-mcp with fake adapters must produce the
  same kanban transitions.
- Live smoke, in order: (a) `vps` adapter launches `sleep 60` lane on hermes-1 and sees it finish;
  (b) `modal` adapter runs a 10-task fanout; (c) `mac` adapter launches a no-op `claude -p` lane.
- Shadow mode (§7.3) for 6 ticks before the orchestrator may launch anything.

## 10. Build order

1. lanes-mcp: schemas, guard rails, `vps` adapter, kanban wiring, tests.
2. Hermes `orchestrator` profile on hermes-1 + `orchestrator-tick` skill + cron (shadow mode).
3. `modal` adapter (depends on the modal-fanout lane's RESULT).
4. `mac` adapter + Tailscale link Mac ↔ hermes-1.
5. Migrate running lanes; 6 shadow ticks; turn on launches.

## 11. Dependencies and open items

- **Tailscale (or reverse SSH) Mac ↔ hermes-1** — needs Connor to log in once (`tailscale up` on both).
- **Messaging target for `hermes send`** — Slack DM or Telegram; Connor picks at step 2.
- **modal-fanout lane** must reach LIVE before step 3.
- **second-brain lane** is still building on hermes-1; step 2 waits for its RESULT.yaml so profiles and
  hardening do not collide.
- to_verify: Hermes kanban behaviour when a task's assignee profile is also the cron tick profile
  (confirm one profile can both own tasks and run the tick).
