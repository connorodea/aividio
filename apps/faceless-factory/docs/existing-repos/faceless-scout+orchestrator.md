# faceless-scout + aividio-orchestrator: existing-repo map

Read-only mapping, 2026-11-26. Sources: `scratchpad/repos/faceless-scout` (2 files) and `scratchpad/repos/aividio-orchestrator` (64 files, one commit `3e0f0a3`, 2026-11-06).

## Summary and maturity

**faceless-scout is an empty stub**: a README and a .gitignore, with one "initial commit". No code. **aividio-orchestrator is a working control plane, not a video factory.** It is a Hermes-driven tool layer (`lanes-mcp`) that defines, launches, tracks and resumes "lanes" (work jobs) on the Mac, Modal and a VPS. It has no discovery, scripting, voice, visuals, render or publish code. The video editing lives in a separate "video-studio" service that is not in these repos. **Maturity: prototype-to-working for orchestration only** (about 186 unit test functions, no `.github/` CI, the Hermes brain is paused for lack of OpenRouter credit, and 8 of 20 TASKS are blocked, mostly on live smokes and credits).

## Stage map

| Stage | What exists (path / entry point) | Status |
|---|---|---|
| 1 DISCOVER | faceless-scout README only. Orchestrator has a sample lane `faceless-scout` ("YouTube discovery + faceless check", `docs/specs/2026-11-05-orchestrator-design.md` §4.5). No scraping code. | missing |
| 2 REVERSE-ENGINEER | none | missing |
| 3 SCRIPT | none in these repos | missing |
| 4 VISUALS | none here. Target architecture lists B-roll/zoom/hook overlays as "built" in video-studio (external). | missing here |
| 5 VOICE | none | missing |
| 6 ASSEMBLE | none here. video-studio tools: captions, cuts, reframe, diarize (external). | missing here |
| 7 PUBLISH | none. YouTube Analytics ingestion is gap #2 in `docs/architecture/2026-11-06-target-architecture.md`. | missing |
| 8 ORCHESTRATION | `src/lanes_mcp/server.py` (MCP server, `lanes-mcp`), `service.py`, `runner.py`, `kanban.py`, `store.py`, `guards.py`, `brain_gate.py`, `usage.py`, `lane_gen.py`, adapters `mac`, `modal`, `vps`, `deepagent`. Lane tools: lane_list, lane_launch, lane_status, lane_relaunch, lane_result, lane_create (11 tools per ORCH-005). Hermes brain: `hermes/skills/orchestrator-tick`, systemd timer in `deploy/hermes-1`. | partial |

Discover the wider stack via `docs/TASKS.yaml`: 12 done, 8 blocked (ORCH-011, 013 to 018, 020).

## Formats, niches, styles

None. Neither repo contains a video format (16:9 or 9:16), niche, or style profile. The only domain term is "faceless" in the sample lane and in test fixtures (`tests/test_lane_gen.py`, `tests/test_backlog.py`).

## External services and env var names

Names only, values not read.

- **LLM**: `OPENROUTER_API_KEY` (read by `deepagent_worker.py`). Models: DeepSeek V4.1 Flash via OpenRouter (brain and Modal workers). Config key: `openrouter_key_file` (path to a key file).
- **Claude Code on Mac**: the adapter scrubs `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `GITHUB_TOKEN`.
- **Modal**: `MODAL_PROFILE` (must be `connorodea`).
- **Hermes / Telegram**: `HERMES_HOME`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HOME_CHANNEL` (in `docs/plans/2026-11-06-phase2-hermes-brain.md`).
- **lanes-mcp**: `LANES_MCP_CONFIG`, `LANES_MCP_ENV`.
- **Todoist**: `todoist_bin` config key (`td` CLI), label `approved`.
- **Not found**: YouTube Data/Analytics API, TTS, image/video generation, object storage.

## How to run the pipeline for one video

No command in these repos produces a video. The closest runnable path is lane orchestration:

1. `cd aividio-orchestrator && uv sync`
2. Write `orchestrator.yaml` (see `docs/SMOKE.md`) and set `LANES_MCP_CONFIG=/path/to/orchestrator.yaml`.
3. Start the server with `lanes-mcp`. Generate lane files with `lanes-gen`.
4. From the MCP client: `lane_create` (approval required), then `lane_launch <lane_id>`, then `lane_result <lane_id>`.
5. Smoke example: `examples/smoke-sleep/lane.yaml` (runtime `vps`).

## Gaps to "discover outliers -> reverse-engineer -> many formats"

1. **faceless-scout needs building from zero**: scraper or YouTube Data API client, outlier scoring (views vs channel median), channel store.
2. **Reverse-engineering pipeline**: yt-dlp download, Whisper transcript, frame sampling, LLM-based script and style extraction into a versioned profile schema. None of it exists.
3. **Profile and format schema**: no `aividio`-style schema for niches, 16:9 vs 9:16 formats, or style presets.
4. **Generation stages**: script, image/video, TTS and music providers are all absent here. The video-studio service would have to be wired in, or they must be built.
5. **Publish stage**: YouTube upload, scheduling and analytics ingestion are absent (gap #2).
6. **Sharing the video-studio code**: the render and caption capabilities are only described, not present. Its repo must be mapped separately before a decision.
7. **Orchestrator blockers**: OpenRouter credit (ORCH-012/017/018), the Mac-to-VPS link (ORCH-011), and live smokes for Modal and deepagent (ORCH-013/020).
8. **Hygiene**: no CI, and the `aividio-orchestrator` clone has a single squashed commit.
