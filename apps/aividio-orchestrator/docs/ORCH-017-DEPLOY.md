# ORCH-017 — brain spend cap deploy record (hermes-1, 2026-11-06)

Code: `cb7d0d6` (PR #9, ORCH-003). Status: **BLOCKED** — files deployed and the gate works, but no tick has
used the new code yet (see "Blocker"). No secret values appear below.

## Steps

| Step | Command (abridged) | Actual result |
|---|---|---|
| code | `rsync -a --backup --backup-dir=/home/connor/aividio-orchestrator-pre-orch017 … /opt/aividio-orchestrator/`; `uv sync --frozen --no-dev` | `lanes-mcp==0.1.0` reinstalled; `.venv/bin/lanes-mcp-brain-gate` present |
| key | `sed -n 's/^export OPENROUTER_API_KEY=//p' ~/.zshrc` (no `source`) piped to `ssh … 'umask 077; set -o noclobber; cat > /etc/lanes-mcp/openrouter.key'` | `-rw------- connor connor 74 B`; outside `.env` |
| key check | `OpenRouterUsage("/etc/lanes-mcp/openrouter.key").total_usd()` (free `GET /api/v1/key`) | `257.82…` — the key works; the large total shows it is shared with Mac agents (ORCH-018) |
| config | backup `/home/connor/orchestrator.yaml.pre-orch017`; `runtime_caps_usd: {vps: 10, brain: 10}`; append `openrouter_key_file: /etc/lanes-mcp/openrouter.key` | `load_config` → `{'vps': 10.0, 'brain': 10.0} /etc/lanes-mcp/openrouter.key` |
| unit | `rsync --backup --suffix=.pre-orch017 orchestrator-tick.service ~/.config/systemd/user/`; `daemon-reload` | `ExecCondition=…/lanes-mcp-brain-gate`; manual run `gate_exit=0` |
| skill | `rsync --backup --suffix=.pre-orch017 SKILL.md …/skills/orchestrator-tick/` | step 1 now handles the brain refusal |
| tick | `tail /srv/lanes/ticks.log` after 20:20Z | `20:26:20Z [shadow] lanes=1 … refused=0` — **no `cost=`** |

Brain cap `10` USD/month mirrors the existing `vps: 10`; change it in `/etc/lanes-mcp/orchestrator.yaml`.

## Blocker

Since the cron job was resumed (20:05Z) a Hermes gateway runs it:
`pid 36709  hermes_cli.main --profile default gateway run --quiet --idle-exit` (session scope, not the timer unit),
with a child `lanes-mcp` `pid 36807` started 20:04:59Z. That child loaded the pre-deploy code and config, so
`tick_record` has no usage source. The loop may not kill pids it did not start.

Side effect: ticks run by the gateway do not pass through the timer's `ExecCondition`. Once lanes-mcp restarts,
`lane_list`'s brain refusal still stops an over-cap tick, but only after the LLM call that asks for it.

## To unblock (Connor)

1. Restart the gateway once so lanes-mcp reloads, e.g. kill pid 36709 and let the next `hermes cron tick` / resume
   respawn it — or stop it and keep only the timer (the phase 2 design, which keeps the ExecCondition gate).
2. Within ~12 min: `ssh HetznerVS-Hermes-1 'tail -2 /srv/lanes/ticks.log'` — first line `cost=$0.0000` (baseline),
   the next a real delta.

## Rollback

`cp /home/connor/orchestrator.yaml.pre-orch017 /etc/lanes-mcp/orchestrator.yaml`;
`mv ~/.config/systemd/user/orchestrator-tick.service.pre-orch017 ~/.config/systemd/user/orchestrator-tick.service`;
`systemctl --user daemon-reload`. Old code: `/home/connor/aividio-orchestrator-pre-orch017`.
