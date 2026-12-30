# Phase 2 — live install record (hermes-1, 2026-11-06)

Plan: `docs/plans/2026-11-06-phase2-hermes-brain.md`. Code: PR #6 (squash `06bd5a5`).
Status: **PARTIAL** — everything installed; the cron job is **paused** because OpenRouter credit is negative.
No secret values appear below.

## Task 9 — install (no LLM)

| Step | Command (abridged) | Actual result |
|---|---|---|
| 1 read-only | `loginctl show-user connor -p Linger; ls .env; list-timers; cat orchestrator.yaml` | `Linger=yes`; `.env` absent; 0 timers; config owned `connor:connor` (no sudo needed) |
| 2 code | `rsync -a --backup --backup-dir=/home/connor/aividio-orchestrator-pre-p2 … /opt/aividio-orchestrator/`; `uv sync --frozen --no-dev` | synced `06bd5a5`; 30 prior files kept in the backup dir; dev deps removed from the venv |
| 3 config | append to `/etc/lanes-mcp/orchestrator.yaml` (backup `/home/connor/orchestrator.yaml.pre-p2`) | `load_config` → `shadow telegram /srv/lanes/ticks.log` |
| 4 secrets | piped `printf … \| ssh … 'umask 077; set -o noclobber; cat > .env'` | `3` lines, mode `-rw-------` |
| 5 Telegram | `hermes send --to telegram --json "AIVIDIO orchestrator phase 2: Telegram test from hermes-1"` | first try: `python-telegram-bot not installed` → installed the pinned extra (deviation P2-3) → `{"success": true, "platform": "telegram", "message_id": "7", "note": "Sent to telegram home channel"}` |
| 6 MCP | `hermes mcp add lanes --command /opt/aividio-orchestrator/.venv/bin/lanes-mcp --env LANES_MCP_CONFIG=… HERMES_HOME=…` | first try: Hermes `mcp` SDK missing → installed the pinned extra (P2-4); `hermes mcp test lanes` → `Connected (1817ms)`, `Tools discovered: 10` |
| 7 skill | `rsync -a --ignore-existing hermes/skills/orchestrator-tick …/skills/`; `hermes skills list` | `orchestrator-tick │ local │ local │ enabled` |
| 8 model | `hermes config set model.provider openrouter`; `hermes config set model.default deepseek/deepseek-v4.1-flash-1017` | `model: {provider: openrouter, default: deepseek/deepseek-v4.1-flash-1017}` (backup `/home/connor/hermes-orchestrator-config.yaml.pre-p2-model`) |
| 9 units | rsync units to `~/.config/systemd/user/`; `daemon-reload`; `enable --now orchestrator-tick.timer` | timer active; first run 12:24:44 MST → `Finished`, `Result=success`, `ExecMainStatus=0`, 1.07 s CPU; `/var/lib/lanes-mcp/tick.lock` created |

## Task 10 — cron job

| Step | Result |
|---|---|
| 1 credit | OpenRouter balance **-0.20** (≤ 0) |
| 2a | `hermes cron create "every 10m" "Run one orchestrator tick." --name orchestrator-tick --skill orchestrator-tick --deliver local --failure-deliver telegram --workdir /srv/lanes --catch-up off --paused --paused-reason "OpenRouter credit is negative"` → job **`1d29c4d09265`**, `[paused]` |
| queue | `needs_connor` item 1 added in `/var/lib/lanes-mcp/state.db`: top up OpenRouter, then resume the job (exact command below). The first unpaused tick sends it to Telegram via `needs_connor_notify`. |
| first tick | skipped: credit ≤ 0, job paused |

`hermes cron status` still prints "No scheduler is serving profile 'default'". Only the gateway's scheduler loop writes
`cron/ticker_heartbeat`; `hermes cron tick` calls `cron.scheduler.tick(headless=True)`, which runs due jobs. The warning is
expected with the timer design (no gateway).

## To go live (Connor)

1. Top up OpenRouter: https://openrouter.ai/settings/credits
2. `ssh HetznerVS-Hermes-1 'HERMES_HOME=/var/lib/hermes-orchestrator /opt/hermes-orchestrator/venv/bin/hermes cron resume 1d29c4d09265'`
3. Within ~12 min: `ssh HetznerVS-Hermes-1 'tail -1 /srv/lanes/ticks.log'` should show `[shadow] lanes=`.

## Kill switch

`hermes pause --reason stop` (with `HERMES_HOME=/var/lib/hermes-orchestrator`), or `systemctl --user stop orchestrator-tick.timer`,
or `touch /srv/lanes/PAUSE`.
