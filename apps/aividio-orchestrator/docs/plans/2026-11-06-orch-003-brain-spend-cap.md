# ORCH-003 — brain spend cap

Spec 6 "Budget". The Hermes brain's own LLM cost goes into the spend ledger as runtime `brain`;
a tick is refused once month-to-date brain spend reaches `runtime_caps_usd.brain`.

## Cost source

- `usage.OpenRouterUsage(key_file)`: `GET https://openrouter.ai/api/v1/key` returns `data.usage`, the
  key's cumulative USD. This call is free (no completion). The key is passed by file path (spec 6 Secrets),
  config `openrouter_key_file`. Any error returns `None` (cost unknown, nothing recorded).
- Per-tick cost = this reading − the previous reading (table `brain_usage`). First reading = baseline (0).
  A drop (new key, reset) re-baselines (0). The key may be shared with other agents, so the delta can
  over-count. For a cap, over-counting is the safe side.

## Where it is enforced

1. `lanes-mcp-brain-gate` CLI, run as `ExecCondition=` in `orchestrator-tick.service`: exit 1 skips the tick
   before any LLM call. Exit 0 = under cap or no cap.
2. `lane_list` (first tool of every tick) returns `{"refused": ...}` over cap — second line of defence.

## Record

`tick_record` reads usage, writes the delta as a `spend` row (`lane_id=_brain`, `runtime=brain`) and appends
`cost=$x brain_mtd=$y` to the tick line. Returns `cost_usd`.

## Not in this task

Deploy to hermes-1 (a key file outside `.env`, the unit change) — new task ORCH-017.
