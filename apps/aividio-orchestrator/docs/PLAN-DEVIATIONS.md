# Plan deviations — Phase 1 lanes-mcp

Deviations from `docs/plans/2026-11-06-phase1-lanes-mcp.md`. Each is the smallest change that makes the
plan's own tests pass.

| # | Task | Change | Reason |
|---|---|---|---|
| 1 | 5 (guards) | `schemas.LANE_ID` `{1,62}` → `{0,62}` (1-char ids allowed) | `tests/test_guards.py` builds lanes with ids `x` and `y`; the Task 3 regex required ≥ 2 chars, so 6 guard tests failed in fixture setup. A 1-char id is harmless; `Bad_ID` is still rejected. |
| 2 | 9 (gate) | `pyproject.toml` `[tool.ruff] extend-exclude = ["docs"]` | ruff 0.17.4 (resolved by `ruff>=0.6`) formats Python code blocks inside Markdown, so `ruff format --check .` failed on the plan doc itself. The plan's code blocks are reference text, not package code. |
| 3 | 9 (gate) | Wrapped 4 lines > 110 chars (docstrings in `kanban.py`, `store.py`, `tests/fakes.py`; the `spend` DDL line in `store.py`) | `ruff check` E501. Text unchanged, line breaks only. |
| 4 | 9 (gate) | Ran `uv run ruff format .` once, as the plan's Step 5 allows | Reflowed plan code in 9 files (layout only). |
| 5 | 10 (server) | `pyproject.toml` `mcp>=1.2` → `mcp>=1.2,<2` (resolves mcp 1.30.0) | `uv sync` resolved mcp 2.3.0, which removed `mcp.server.fastmcp` (FastMCP renamed `MCPServer`). Pinning below 2 keeps the plan's server code as written. Porting to mcp 2.x is a later, separate change. |
| 6 | 11 (live) | `Kanban.ensure` passes `--max-retries max(1, lane.max_retries)` (+ test) | Live probe of Hermes v0.22.7: `kanban: --max-retries must be >= 1 (got 0)`. The smoke lane uses `max_retries: 0` (no relaunch). Kanban's value is only its failure circuit breaker; lanes-mcp enforces the relaunch limit itself. |
| 7 | 11 (live) | Orchestrator Hermes = separate v0.22.7 editable install in `/opt/hermes-orchestrator`; `hermes_bin` set in config; `systemd_scope: user` | hermes-1 had only the second-brain's Hermes v0.19.0 (no `--completion-contract`; PyPI max 0.19.0). The brief forbids touching the second-brain install. See `docs/SMOKE.md`. |

# Plan deviations — Phase 2 Hermes brain

Deviations from `docs/plans/2026-11-06-phase2-hermes-brain.md`.

| # | Task | Change | Reason |
|---|---|---|---|
| 1 | 2 (config test) | `from pathlib import Path` and `Config` imported at the top of `tests/test_config.py`, not appended mid-file | An import below other code is ruff E402; the gate would fail. |
| 2 | 4 (store test) | Re-split the old-DB DDL string in `test_notified_column_added_to_old_db` | ruff E501 (112 > 110). Text unchanged. |
| 3 | 9 Step 5 | Installed `python-telegram-bot[webhooks]==22.8` into `/opt/hermes-orchestrator/venv` (`uv pip install --python …`) | `hermes send` failed: "python-telegram-bot not installed". Pin = Hermes `pyproject.toml` `telegram` extra. Used `uv pip` on the orchestrator venv instead of `hermes pm install`, so nothing outside that venv changes. |
| 4 | 9 Step 6 | Installed `mcp==2.3.0`, `httpx2==2.15.1`, `starlette==1.9.0` into the same venv; piped `Y` to `hermes mcp add` | Hermes' MCP client needs its `mcp` extra (pins from its `pyproject.toml`). `mcp add` asks "Enable all 10 tools? [Y/n/select]" and cancels on EOF. lanes-mcp keeps `mcp<2` in its own venv; separate venvs, no conflict. |
| 5 | 9 Step 8 | Keys `model.provider` = `openrouter`, `model.default` = `deepseek/deepseek-v4.1-flash-1017` | Keys from Hermes `config.py` (canonical `model.default`). Dated snapshot chosen over the rolling `deepseek/deepseek-v4.1-flash` alias. |
| 6 | 9 Step 2-3 | rsync with `--backup --backup-dir=/home/connor/aividio-orchestrator-pre-p2`; config backups before append/set | Litigation hold: nothing replaced without a kept copy. |
| 7 | 10 | `hermes cron status` warns "no scheduler" with the timer running | Only the gateway writes `cron/ticker_heartbeat`; `hermes cron tick` runs `cron.scheduler.tick(headless=True)`. Cosmetic. |

ORCH-005 (2026-11-06): the `mcp<2` rows above are superseded. lanes-mcp now pins `mcp>=2` (2.3.0) and uses `mcp.server.mcpserver.MCPServer`; the `<2` pin is gone. Both venvs on hermes-1 now run mcp 2.3.0.

# Plan deviations — ORCH-006 mac adapter

No plan doc; these are the places the design's 4.4/8 text left a choice.

| # | Change | Reason |
|---|---|---|
| 1 | `Handle.log_path: str \| None = None` added to `adapters/base.py` | The mac lane's output is a file, not journald, and `logs(handle)` only receives the handle. Default keeps every existing vps handle equal. |
| 2 | mac `mtime` uses `stat -f %m` (BSD), not vps `stat -c %Y` (GNU) | The target is macOS; GNU `stat -c` does not exist there. |
| 3 | `MacAdapter` reads `prompt_file` from `lanes_root/<lane.id>/<prompt_file>` | Spec 4.5 says prompt_file is relative to the lane dir; the lane dir lives on the orchestrator, while `workdir` is the Mac repo. |
| 4 | ssh failure (exit 255) during `start` or `alive` raises `AdapterError("mac unreachable: ...")`; `read/mtime` return None | Spec 8: a Mac lane stays blocked and is never relaunched. `alive` must raise, not return False: `relaunch` treats False as dead and closes the handle of a lane that may still run on a sleeping Mac (verifier fix). |

# Plan deviations — ORCH-007 modal adapter

No plan doc; these are the places the design's 4.4 text left a choice.

| # | Change | Reason |
|---|---|---|
| 1 | `alive` = `kill -0` on the local `fanout run` / `modal run` client pid, not "Modal app state + results JSONL growth" | `fanout run` blocks until the Modal pool ends and writes results itself, so the client pid is a true liveness signal and needs no Modal API call. Results land in `workdir/.lanes/<lane>-<attempt>.results.jsonl` (default `--out`) for `lane_result`/the brain to read. |
| 2 | Only `fanout run` and `modal run` are accepted; a command that names `MODAL_PROFILE` is refused; the adapter exports `MODAL_PROFILE=connorodea` | Spec "enforced by the adapter". No `modal deploy` / secret commands can go through a lane. |
| 3 | A `prompt_file` lane becomes a one-task manifest `{"id": <lane>, "prompt": <text>}` | That is the `modal-fanout` manifest row shape (`runner.py` PASSTHROUGH keys). |
| 4 | The fanout manifest's text goes through `check_litigation` before launch | The service only checks lane fields and prompt_file; manifest prompts are what the pool actually runs. |
| 5 | `store.handles` gets a `log_path` column (alter on old DBs) | Verifier fix: `active_handle()` dropped `Handle.log_path`, so `logs()` for mac and modal lanes returned "" after any store round-trip. |

# Plan deviations — ORCH-008 deepagent adapter

Plan: `docs/plans/2026-11-06-orch-008-deepagent-adapter.md`. Decision: DEC-ORCH-0001
(`/Volumes/ToshibaODEA/lanes/orchestrator-p1/DECISION-agent-stack.yaml`).

| # | Change | Reason |
|---|---|---|
| 1 | The graph runs in a separate worker process (`python -m lanes_mcp.deepagent_worker`) in its own venv (`deepagent_python`) | lanes-mcp stays free of LangChain; the deepagents stack pins its own langchain-core. Same nohup + pid supervision as the modal adapter. |
| 2 | Resume = attempt N copies the last checkpoint of thread `<lane>-<N-1>` into thread `<lane>-<N>` (`--resume-thread`) | The decision says both "thread_id = lane id + attempt" and "relaunch resumes from the last checkpoint"; every launch increments the attempt, so resume has to bridge two threads. |
| 3 | `runtime: deepagent` requires `prompt_file`; a `command` alone is refused by the schema | A deep agent runs a prompt, not a shell command. |
| 4 | A graph crash writes RESULT.yaml `PARTIAL` (exit 1); a RESULT.yaml older than this run is replaced | PARTIAL is not in `done_when`, so the brain sees the error and may relaunch; a stale PARTIAL from attempt N-1 must not hide attempt N's result. |
| 5 | `DeepAgentGraph` (the real runner) has no tools wired yet (no lanes-mcp via langchain-mcp-adapters, no sandboxed shell backend) and reports `cost_usd: null` | done_when is unit tests with a fake graph; the real runner was never executed (deps not installed, no paid calls). Tools, sandbox, cost and the live run are ORCH-020. |

# Plan deviations — ORCH-020 deepagent live (code part)

Plan: `docs/plans/2026-11-07-orch-020-deepagent-live.md`.

| # | Change | Reason |
|---|---|---|
| 1 | The lane agent gets only `lane_list`, `lane_status`, `lane_result`, `budget_check` from lanes-mcp | DEC-ORCH-0001 says "lanes-mcp via langchain-mcp-adapters" without a tool list. A lane that can launch, relaunch or create lanes routes around the brain and the approval markers (spec 5.5). |
| 2 | "Sandboxed" = deepagents `FilesystemBackend(root_dir=workdir, virtual_mode=True)` and no shell backend | No `execute` tool means nothing runs on the host. virtual_mode blocks `..` and absolute paths outside the workdir; deepagents says it is not process isolation, so a shell backend needs a real sandbox first (later task). |
| 3 | The graph runs async (`astream`, `AsyncSqliteSaver`, `aiosqlite` pinned) | MCP tools from langchain-mcp-adapters are async-only. |
| 4 | Model built with `disable_streaming=True` and `extra_body.usage.include` | OpenRouter's `usage.cost` reaches `response_metadata.token_usage` only on a full (non-streamed) response. |
| 5 | lanes-mcp runs from its own venv (`deepagent_lanes_mcp` = its binary) | The deepagent venv's `mcp` is 1.x (langchain-mcp-adapters' client); lanes-mcp needs mcp 2.x. The stdio test takes `LANES_MCP_PYTHON`. |
| 6 | requirements.txt uses GitHub archive tarballs of the pinned commits, not `git+` | Two `git+` clones of the langchain monorepo failed with early EOF; the tarball of the same commit installed. |
| 7 | The live smoke lane and the hermes-1 install are not done | Paid model calls. ORCH-020 stays `blocked` on Connor's spend approval. |
