# Live smoke — vps adapter on hermes-1 (2026-11-06)

Plan Task 11. Result: **pass**. lanes-mcp at main `2986f71`.

## Setup (separate from the second-brain install)

| Item | Value |
|---|---|
| Host | `HetznerVS-Hermes-1` (hermes-1, cax11, Ubuntu 24.04), user `connor` (not root) |
| systemd scope | `user` (user bus ok; `Linger=no`) |
| lanes-mcp | `/opt/aividio-orchestrator` (rsync of this repo, `uv sync`) |
| Hermes for the orchestrator | v0.22.7, editable install from tag `v0.22.7` in `/opt/hermes-orchestrator/{src,venv}` |
| HERMES_HOME | `/var/lib/hermes-orchestrator` (`hermes kanban init`) |
| Config | `/etc/lanes-mcp/orchestrator.yaml` |
| Lanes root / state | `/srv/lanes`, `/var/lib/lanes-mcp/state.db` |
| uv | 0.13.7 in `~/.local/bin` (installer run with `UV_NO_MODIFY_PATH=1`) |

The second-brain install (`/opt/hermes`, Hermes v0.19.0, home `/srv/vault/plain/hermes`) was not changed.
v0.19.0 cannot be used: its `kanban create` has no `--completion-contract`, and PyPI has nothing newer, so the
orchestrator gets its own v0.22.7 (the version the plan's facts were verified against). Hermes refuses wheel
builds by design, so it is an editable install plus `uv sync --frozen --no-dev` of its `uv.lock`.

`/etc/lanes-mcp/orchestrator.yaml`:
```yaml
lanes_root: /srv/lanes
state_db: /var/lib/lanes-mcp/state.db
ssh_targets: {local: local}
systemd_scope: user   # Step 1: user connor (not root), user bus ok
runtime_caps_usd: {vps: 10}
hermes_bin: /opt/hermes-orchestrator/venv/bin/hermes
```

## Step 1 — read-only checks

```
$ ssh HetznerVS-Hermes-1 'whoami; python3 --version; command -v uv hermes; systemctl --user status ... && echo user-bus-ok'
connor
Python 3.12.3
user-bus-ok
```
(`uv` and `hermes` were not on PATH; see Setup.)

## Step 4 — smoke through LaneService (no LLM)

Run on hermes-1 with `LANES_MCP_CONFIG=/etc/lanes-mcp/orchestrator.yaml HERMES_HOME=/var/lib/hermes-orchestrator
PATH=/opt/hermes-orchestrator/venv/bin:$PATH`, the Python script from plan Task 11 Step 4, unchanged. Actual output:

```
{'lane': 'smoke-sleep', 'task_id': 't_3158082f', 'attempt': 1, 'runtime': 'vps', 'ref': 'lane-smoke-sleep-1'}
True
{'lane': 'smoke-sleep', 'done': True, 'result': {'schema': 'aividio.lane_result/v1', 'status': 'LIVE', 'summary': 'smoke-sleep finished', 'artifacts': [], 'prs': [], 'cost_usd': None, 'needs_connor': [], 'to_verify': []}}
[('smoke-sleep', 'done')]
schema: aividio.lane_result/v1
status: LIVE
summary: smoke-sleep finished
inactive
```

Lines: launch dict (`ref: lane-smoke-sleep-1`) · `alive` after 5 s = `True` · `result` after 65 s = `done: True`,
status LIVE · kanban `('smoke-sleep', 'done')` · the lane's own RESULT.yaml · unit `inactive` after exit.
All match the plan's expected output.

## Found by this smoke

- Hermes `kanban create --max-retries 0` is rejected → fixed in PR #3 (deviation 6).
- For phase 2 (cron tick, long lanes): user units need `sudo loginctl enable-linger connor`, or they stop at
  logout. Not needed for this smoke (it ran inside the ssh session).
