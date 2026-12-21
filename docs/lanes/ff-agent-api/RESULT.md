# ff-agent-api RESULT (2026-11-05)

**PR: https://github.com/connorodea/video-studio/pull/134** — "feat: agent video-editing API + MCP server", base `feat/agent-edit-surface` (#130, the top of the VS-13 stack #122–#130), head `feat/agent-video-api`. **Not merged. Nothing deployed. No production container touched. No force-push, no branch deleted.**
Head at writing: `10a2fa4` (+ this file). Author on every commit: Connor O'Dea <102129457+connorodea@users.noreply.github.com>.

The agent stack was read first (PRs #122–#130 and `plan.json`'s VS-13 tasks) and **extended**: the REST API is new routes beside it; natural-language editing runs through the existing `/v1/agent/...` conversations, tools, permission modes, grants, budget and cost ledger; studio jobs are rows of the existing `jobs` table. No second agent, session system, cost tracker or permission model.

## Capabilities

| # | Capability | State | Notes |
|---|---|---|---|
| 1a | Upload: multipart + resumable | **done** | `POST /v1/studio/media` (≤ 512 MB) and the existing chunked `/v1/uploads` + `POST /v1/studio/projects` |
| 1a | Import from URL | **done** | job `studio_import`; https only, netguard + pinned IP, redirects re-checked, plan size cap; tested with a mock transport, never against the real internet |
| 1a | Projects / folders / search | **done** | list, folders, `q` over names and transcript text, rename/move, soft delete |
| 1b | Word-level transcription | **done** | faster-whisper (free, local), model size per request; real `tiny.en` run on a generated 3 s espeak clip passes |
| 1b | Export txt / srt / vtt / json | **done** | original or edited (retimed) |
| 1c | Transcript operations (delete / keep / reorder) | **done** | `delete_words`, `keep_words`, `move_words`, `delete_range`, `keep_range`, `reset`; source word numbers never shift |
| 1c | Filler and long-silence removal, undoable edit list | **done** | `remove_fillers`, `remove_silences`; `studio_edits` keeps before/after cut + diff; `edits/undo` |
| 1c | Captions regenerate from the edited transcript | **done** | render burns captions from edited words; `captions.srt` + `transcript.*` of the cut |
| 1d | Natural-language editing agent endpoint | **done** | `POST …/instructions` = one turn of the existing agent with the new tools; returns edits + combined diff + jobs. Needs `VS_AGENT_ENABLED`; tested on the real SDK with a scripted transport, never against a live model |
| 1e | 9:16 clips from long media | **done** | existing clip finder; each clip rendered with captions; tested on a 40 s clip with a synthetic transcript |
| 1f | Timeline export OTIO + FCPXML + EDL | **done / unproven in an editor** | frame-exact; parsed and arithmetic-checked, **not opened in Resolve/Premiere/Final Cut**; OTIO read-back test skipped (library not installed) |
| 1g | Render / publish, signed links, jobs list/get/wait/cancel | **done** | `GET /v1/jobs/{id}?wait_s=` long-poll (≤ 30 s, 16 waiters); links via the existing `/files` |
| 1h | Topic → animated long-form video as a job | **partial** | adapter + job + project creation + auto-transcription done and tested with the `fake` backend. The real AnimationUnlimited generator was **never run** (always paid LLM + image APIs; 16:9 only; its `pyproject` seems to omit the `spec` package). **Off by default.** |
| 1i | Voice clean-up | **done** | denoise + EQ + two-pass loudness; measured −16.0 LUFS ±0.1 on synthetic tones; **not tuned or listened to on real voices** |
| 1i | Phrase re-voice | **partial** | TTS phrase + crossfaded splice + transcript/cut remap work and are tested. Needs a voice (not a clone of the original speaker). Picture is held/cut to fit: lips will not match. |
| 2 | MCP server | **done** | 31 tools (5 existing + 26 new) in `video_studio.mcp_server`; setup in `docs/AGENT_API.md` (`claude mcp add …`) |
| 3 | Per-tenant usage metering | **done** | `studio_usage` rows (media minutes, renders, images, animated minutes, TTS chars), `GET /v1/studio/usage`; recorded, not billed |
| 3 | Rate limits per key | **done** | new `studio` bucket (burst 10, 1 per 5 s) for job-starting calls; read/write/upload unchanged |
| 5 | `docs/AGENT_API.md` | **done** | capability table, auth, job model, curl + MCP examples, honest comparison with a desktop editor |

## Endpoints (22 new + one parameter)

`POST /v1/studio/media` · `POST /v1/studio/media/import` · `POST|GET /v1/studio/projects` · `GET /v1/studio/folders` · `GET|PATCH|DELETE /v1/studio/projects/{id}` · `POST …/transcribe` · `GET …/transcript?format=&edited=` · `POST|GET …/edits` · `POST …/edits/undo` · `POST …/instructions` · `POST …/render` · `POST …/clips` · `POST …/cleanup` · `POST …/revoice` · `GET …/timeline?format=otio|fcpxml|edl` · `POST /v1/studio/animations` · `GET /v1/studio/usage` · `GET /v1/studio/capabilities`; plus `GET /v1/jobs/{id}?wait_s=` and `kind` on `JobOut`.

**Agent tools added (15):** `list_projects get_project get_transcript edit_transcript undo_edit list_edits transcribe_project render_project make_clips clean_audio revoice_phrase make_animated_video get_studio_usage get_studio_capabilities delete_project` (the last needs a grant; the six that start work are `paid`).

**MCP tools (31):** `create_job job_status job_files list_templates list_voices` + `upload_media import_media_from_url create_project list_projects list_folders get_project update_project delete_project transcribe get_transcript edit_transcript list_edits undo_edit edit_with_instruction render make_clips clean_audio revoice_phrase export_timeline make_animated_video list_jobs wait_for_job cancel_job download_job_files get_studio_usage get_studio_capabilities`.

## Tests, by gate (local; Docker was down, so the compose-Postgres gate could not run — see below)

Environment: local brew Postgres 17 on :5432, private DB names per run (`VS_TEST_DATABASE_URL`), ffmpeg 8, faster-whisper `tiny.en` cached.

| Gate step | Result |
|---|---|
| `ruff check src tests migrations scripts` | pass |
| `ruff format --check` | pass (261 files) |
| `scripts/license_check.py` | 110 runtime packages: ALLOW 110, WARN 0, DENY 0 (the optional `animation` extra is not installed here, so its tree — openai, opencv-python-headless, onnxruntime — was not scanned) |
| `alembic upgrade head` + `alembic check` | pass ("No new upgrade operations detected") |
| New + touched suites (`tests/test_studio_*.py`, `test_mcp_server.py`, `test_agent_surface.py`, `test_upload_api.py`, `test_docs.py`, `test_webhooks.py`) | **248 passed, 1 skipped** (OTIO read-back needs `opentimelineio`) at `10a2fa4`; includes 27 API tests, 11 agent-tool tests, 10 MCP tests, 30 word-edit, 34 timeline-export, 30 audio, 29 animation-adapter tests and the real-whisper test |
| Full suite (4 parallel shards, run at `39e13fa`, before the last fix) | 1,871 run: **1,851 passed, 16 failed, 4 skipped** (3 deselected by the repo's markers); every failure analysed below |
| `scripts/gate.sh --docker`, `--web`, `--post-status` | **not run** (Docker down; `local-gate` status was **not** posted, so the merge ruleset is not satisfied yet) |

The 16 failures in the full run:
- **Real regression, fixed (1):** `test_upload_api::test_upload_then_caption_job_produces_a_short`. My file name `edl.json` collided with the caption pipeline's own; renamed to `cut.json` (`10a2fa4`); passes.
- **Fail the same way on the base branch `4f94050` (7):** `test_metadata::test_write_bundle_writes_both_files_and_resumes…`, `test_visuals::test_stock_job_on_an_ai_server_renders_with_zero_paid_media_calls` (espeak writes no wav in this environment), `test_agent_schedules::test_a_run_makes_a_real_job_in_a_new_conversation…`, `test_agent_sessions` × 3 (`wait=false` background runs), `test_menu_app::test_cancel_running_job`.
- **Failed only under four-shard load, pass alone on my branch (8):** `test_agent::test_chat_creates_a_real_job_for_this_tenant`, `test_agent::test_paid_action_limit_refuses_more_videos`, `test_agent_permissions::test_ask_waits_then_yes_runs_exactly_what_was_shown`, `test_observability::test_audit_drops_secret_fields`, `test_agent_sessions` × 2, `test_menu_app` × 2. The menu tests are textual UI tests; a different one failed on each run.
- Earlier, in a first single-process run, two more failed because of my change and were fixed in the tests before the shards ran: `test_agent::test_every_destructive_tool_needs_a_grant…` (new grantable `delete_project`) and `test_budget_running_out_mid_run…` (the tool list grew ~3k tokens, so a $0.002 per-run cap refused the first call; set to $0.004).
I did **not** re-run the whole suite after the last fix, only the 248-test set above.

## Risks for the live app

- Migration `0026`: `jobs.kind NOT NULL DEFAULT 'video'` (metadata-only on PG ≥ 11) + 3 tables. Renumber if merge order differs from #122–#130.
- `jobs.execute()` has one new branch (`kind != "video"`); `available_downloads()` gains `only_existing`; `purge` refuses a job a project is made from; `JobOut` gains `kind`.
- Agent prompt +~3k tokens per call (15 tools; `edit_transcript` schema is 5 KB). Cached after the first call; ≈ $0.0003 an uncached call at the configured Haiku prices.
- Dependencies: `python-multipart` declared; `[tool.hatch.metadata] allow-direct-references`; optional `animation` extra → **private** git repo, pinned `43480f1`; `uv.lock` updated. The Dockerfile installs only `--extra asr` (unaffected). `scripts/gate.sh` now names its extras (it used `--all-extras`, which would need access to the private repo).
- **Overlap with the sibling lane `ff-unify` (`feat/unify-animationunlimited`)**: it merges AU into this repo with `POST /v1/jobs {"kind":"animated"}` and `GET /v1/animation`. My `POST /v1/studio/animations`, `studio_animate` job and `jobs.kind` column overlap with that. The adapter exists for this: when theirs merges, `studio/animation.py`'s backend should call the in-repo module, and the two entry points (and the meaning of `kind`) must be reconciled. Not done here.
- Animated jobs cost the operator real money when enabled; the default is off and the endpoint answers 503.
- A worker that dies mid-job is re-queued by the reaper; `cleanup`, `revoice` and `animate` can then leave a second derived project.
- Long-poll holds a worker thread; capped at 16 waiters server-wide and 30 s.
- Hours-long media was not measured: transcription runs at about real time on CPU; a cut with thousands of segments is one filter graph; a reorder is assembled piece by piece.

## Unverified (said plainly)

- The real AnimationUnlimited generator, any paid provider, and any live LLM for the agent were **never** called; the studio's agent path ran only against a scripted transport.
- FCPXML / OTIO / EDL were not opened in any editor and not validated against Apple's DTD; EDL timecode is non-drop-frame.
- Voice clean-up and re-voice were tested on synthetic tones and a sine "voice", not on recorded speech; no listening test.
- Import-by-URL ran only against a mock transport with faked DNS.
- Deployed behaviour (S3 backend with studio jobs, Redis rate limiter with the `studio` bucket, the dashboard) was not exercised; `scripts/gate.sh --docker` and `--web` were not run.
- The `local-gate` GitHub status was not posted.
- The full suite was not green: 16 failures at `39e13fa`, classified above (1 mine, fixed; 7 also fail on the base; 8 only under load).
