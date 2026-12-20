# ORCH-008 — deepagent adapter (phase 3b)

Source: DEC-ORCH-0001 (`/Volumes/ToshibaODEA/lanes/orchestrator-p1/DECISION-agent-stack.yaml`, Connor 2026-11-06):
Hermes stays the brain; long-running non-coding lanes run as LangChain deep agents. New lane runtime `deepagent`.

## Shape

- `lane.yaml` `runtime: deepagent` needs `prompt_file` (a deep agent runs a prompt, not a shell command).
- `adapters/deepagent.py` `DeepagentAdapter` starts `python -m lanes_mcp.deepagent_worker ...` under nohup, through
  the Runner (FakeRunner in tests). `python` is the venv that holds the pinned deepagents stack
  (`orchestrator.yaml` `deepagent_python`); lanes-mcp itself does not import LangChain.
  Liveness = worker pid (`kill -0`), log = `workdir/.lanes/<lane>-<attempt>.log`, like the modal adapter.
- `thread_id = <lane>-<attempt>`. Attempt N > 1 also passes `--resume-thread <lane>-<N-1>`: the worker copies the
  last checkpoint of the previous attempt into the new thread, so a relaunch resumes instead of starting over.
- `deepagent_worker.py` reads the prompt, re-checks the litigation guard, appends `RULES_TEXT`, writes the
  heartbeat on every graph step, and writes `RESULT.yaml` (aividio.lane_result/v1) when the graph returns:
  `LIVE` on success, `PARTIAL` with the error on a crash (PARTIAL is not done, so the brain can relaunch).
  The graph runs behind a `GraphRunner` protocol; tests use a fake. The real one (`DeepAgentGraph`) imports
  deepagents, langchain-openai (OpenRouter) and the LangGraph SQLite checkpointer lazily.
- Pins: `deploy/deepagent/requirements.txt` records the fork commits (deepagents 70dfbd5, langchain bb6a25a)
  and upstream langgraph versions. Installing them on hermes-1 and a live run are a later task (needs credit).

## Tests (no network, no LangChain import)

1. schema accepts `runtime: deepagent`; refuses it without `prompt_file`.
2. adapter start: argv, thread id, resume thread on attempt 2, model default/override, refuses missing python.
3. adapter alive/logs/stop/read/mtime through FakeRunner / tmp files.
4. worker with a fake graph: heartbeat touched per step, RESULT.yaml LIVE, PARTIAL + exit 1 on crash,
   QL/QB prompt refused before the graph runs, existing RESULT.yaml written by the agent kept.
5. `server.main` wires `deepagent`.
