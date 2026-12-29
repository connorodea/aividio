# ORCH-020 deepagent live — plan (2026-11-07)

Task: `docs/TASKS.yaml` ORCH-020. Decision: DEC-ORCH-0001. Follows ORCH-008 (adapter + worker, fake graph).

## Scope this PR (no paid calls)

1. **Tools.** `DeepAgentGraph` loads lanes-mcp tools through `langchain-mcp-adapters` (stdio, the deployed
   `lanes-mcp` binary, env limited to `LANES_MCP_CONFIG`/`HERMES_HOME`/`PATH`/`HOME`). Only the read-only
   tools reach the agent: `lane_list`, `lane_status`, `lane_result`, `budget_check`. A lane must never
   launch, relaunch or create lanes: that would route around the brain and the approval markers.
   New config `deepagent_lanes_mcp` (path to `lanes-mcp`); unset = no lanes tools. The adapter passes it as
   `--lanes-mcp`.
2. **Sandbox.** deepagents `FilesystemBackend(root_dir=<lane workdir>, virtual_mode=True)`: file tools see
   only the lane workdir; `..` and absolute paths outside it are refused. No shell backend (no `execute`
   tool) — nothing runs on the host.
3. **Async.** MCP tools are async-only, so the graph runs with `astream` on `AsyncSqliteSaver`
   (`aiosqlite` added to the deepagent requirements) inside `asyncio.run`.
4. **Cost.** `ChatOpenAI(extra_body={"usage": {"include": true}})`; OpenRouter returns `usage.cost` per
   call. The worker sums the cost of the AI messages this attempt added (not the ones copied from the
   previous attempt on resume) and writes it as RESULT.yaml `cost_usd`.
5. **Offline proof.** `tests/test_deepagent_graph.py` runs the real `DeepAgentGraph` with a scripted fake
   chat model (no network): sandbox write, sandbox escape refused, cost summed, kill + resume from the
   checkpoint. It skips in the lanes-mcp venv (no deepagents) and runs in the deepagent venv.

## Not in this PR

- The live smoke lane on hermes-1 (a real model call through OpenRouter = paid; the 24h loop makes no paid
  calls) and setting `deepagent_python` in hermes-1 orchestrator.yaml. ORCH-020 stays `blocked` on Connor's
  spend approval after this merges.
