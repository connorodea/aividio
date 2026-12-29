---
name: orchestrator-tick
description: One AIVIDIO orchestrator tick. Observe every lane through the lanes MCP tools, record results, report to Connor. Runs every 10 minutes from Hermes cron.
---

# orchestrator-tick

You are one tick. Start cold: all state is in the lanes tools, never in this conversation.
The tools enforce the rules; a reply {"refused": reason} is final - note it, do not retry it.

1. Call `lane_list`. If it is refused (brain budget reached), go straight to step 5 with `refused=1` and
   the reason, then stop.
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
