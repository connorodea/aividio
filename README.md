# Video Studio

Self-hosted short-form video generation: topic → script → visuals → narration → synced captions →
1080×1920 MP4, through a tenant-scoped API.

Product: **https://aividio.com**. A self-hosted deployment serves its own origin instead; set `VS_PUBLIC_BASE_URL`
to that origin and the Stripe return URLs follow it (see `.env.example`).

## Run it (Docker)

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # paste into VS_SIGNING_SECRET
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # paste into VS_REDIS_PASSWORD (compose requires it)
docker compose up -d --build --wait
docker compose exec api video-studio create-tenant "My team"     # prints the API key once

KEY=vs_...
curl -X POST localhost:8080/v1/jobs -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"topic":"How tides work"}'
curl localhost:8080/v1/jobs/<id> -H "Authorization: Bearer $KEY"          # poll until succeeded
curl localhost:8080/v1/jobs/<id>/files -H "Authorization: Bearer $KEY"    # signed download links
```

Default mode is fully offline and free: template script, generated backgrounds, eSpeak NG voice.
Set `VS_SCRIPT_PROVIDER=openrouter` + `VS_OPENROUTER_API_KEY` for LLM scripts, and
`VS_MEDIA_PROVIDER=pexels` + `VS_PEXELS_API_KEY` for stock video.
Set `VS_EFFECTS_DIR` (or, with Docker, `VS_EFFECTS_HOST_DIR` plus `-f compose.effects.yaml`) to a FilmFusion effects pack to enable the
`vintage-film`, `vhs` and `cinematic` looks: see [docs/EFFECTS.md](docs/EFFECTS.md).

## Caption your own video

Upload a talking-head clip and get back a 1080×1920 short with animated, word-timed captions, pauses and
filler words cut, punch-in zooms and an opening hook title. Dashboard: **Create → Upload video**. CLI:

```bash
video-studio caption talk.mp4 --style highlight --open     # styles: pop, highlight, sweep, emoji, boxed
```

API: `POST /v1/uploads` (resumable chunks) then `POST /v1/jobs {"source_upload_id": ...}` — see
[`docs/API.md`](docs/API.md). Needs the `asr` extra (faster-whisper) on the worker.

## CLI

`video-studio` with no command opens the interactive full-screen app: dashboard, create, live job view, library,
batches, A/B experiments, analytics, templates, account and doctor — see [`docs/CLI.md`](docs/CLI.md).

```bash
video-studio login --url http://localhost:8080      # prompts for the API key; saved with mode 600
video-studio make "How tides work" --open           # live progress, then downloads + storyboard
video-studio jobs                                   # recent jobs table
video-studio watch <id> | show <id> | cancel <id>
video-studio demo                                   # full end-to-end product check, PASS/FAIL table
```

`make`/`show` print the output summary, a scene + caption timeline strip, an audio waveform, and
terminal thumbnails of each scene, and save `contact_sheet.png` next to the MP4.
Set `VS_CLI_RECORD=run.svg` to save the terminal output as an SVG.

## Develop

Workflow rules (worktrees, Conventional Commits, gate, squash merges, releases): [`CONTRIBUTING.md`](CONTRIBUTING.md).

```bash
scripts/setup-dev.sh       # once per clone: git hooks + dependencies
uv sync
docker compose up -d --wait postgres redis
uv run alembic upgrade head
uv run video-studio render "Why sleep matters" --out var/demo     # one job, no API
scripts/gate.sh            # merge gate: ruff + tests (--web, --docker; --post-status marks the PR green)
```

Needs `ffmpeg` and `espeak-ng` on PATH for local renders.

## API (v1)

| Method | Path | Notes |
|---|---|---|
| POST | `/v1/jobs` | `{"topic"}`; optional `Idempotency-Key` header. 202. |
| POST | `/v1/drafts` | Write a script to review first; optional `style`. Then `PATCH` it and `POST /v1/drafts/{id}/render`. |
| GET | `/v1/jobs` | Newest first; `limit`, `before`. |
| GET | `/v1/jobs/{id}` | Status, stage, result summary, error. |
| POST | `/v1/jobs/{id}/cancel` | Queued: cancels now. Running: stops before the next stage. |
| GET | `/v1/jobs/{id}/files` | Signed links (15 min) for `output.mp4`, `captions.srt`, `timeline.json`. |
| GET | `/health` | Liveness. |

## For agents

`POST /v1/jobs` takes a signed `webhook_url`, `GET /llms.txt` describes the API, and `video-studio-mcp` (extra `mcp`) is
an MCP server (video tools plus the studio tools for editing media by its words; see [docs/AGENT_API.md](docs/AGENT_API.md)). See
[docs/API.md](docs/API.md#webhooks).

## Docs

- `docs/CLI.md` — the interactive terminal app: every screen, key and example.
- `docs/API.md` — full API reference (a test fails if a route is undocumented).
- `docs/AGENT.md` — the conversational agent (off by default): tools, limits and the Claude budget.
- `docs/ARCHITECTURE.md` — how it works and which rules the code enforces.
- `docs/OPERATIONS.md` — monitoring, alerts, backup/restore, load testing.
- `docs/EFFECTS.md` — the FilmFusion effects pack: build, templates, render, sync.
- `docs/THREAT_MODEL.md`, `docs/MEDIA_RIGHTS.md` — security and content policy.
- `docs/P0_LICENSE_AUDIT.md` — licenses, pinned upstream commits, obligations.
- `tracker/status.json` — task status keyed by `plan.json` IDs.

No GitHub Actions: the merge bar is `scripts/gate.sh`, run locally.
