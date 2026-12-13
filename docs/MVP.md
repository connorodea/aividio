# Video Studio MVP — Agent CLI + MCP End-to-End Guide

This document describes how to boot the Video Studio backend locally **without Docker** (against host PostgreSQL and
Redis), configure real or offline providers, and run [`scripts/mvp_acceptance.sh`](../scripts/mvp_acceptance.sh) to
verify that an AI agent can drive the full production pipeline using only the `video-studio` CLI and `video-studio-mcp`
over stdio.

## Prerequisites

- **Python / uv:** `uv` installed on `PATH`
- **Host PostgreSQL:** running on `127.0.0.1:55432` with database `video_studio` (user/password `video`/`video`, or
  override via `VS_DATABASE_URL`)
- **Host Redis:** running on `127.0.0.1:6379` (override via `VS_REDIS_URL`)
- **Media tools:** `ffmpeg`, `ffprobe`, and `espeak-ng` (offline TTS fallback) on `PATH`

## 1. Start the local stack without Docker

From a fresh checkout:

```bash
# 1. Install Python dependencies (including mcp and asr extras)
uv sync --all-extras

# 2. Create .env if you do not have one yet
cp -n .env.example .env

# 3. Point at host Postgres (:55432) and host Redis (:6379)
#    Note: .env.example defaults Redis to Docker Compose (:56379 with password), and config.py
#    defaults Postgres to :5432 when VS_DATABASE_URL is omitted. Set both explicitly for host runs.
export VS_DATABASE_URL="postgresql+psycopg://video:video@127.0.0.1:55432/video_studio"
export VS_REDIS_URL="redis://127.0.0.1:6379/0"
export VS_SIGNING_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export VS_PUBLIC_BASE_URL="http://127.0.0.1:8080"
export VS_DATA_DIR="./var/data"

# 4. Run database migrations
#    Use `uv run --no-sync` (or `.venv/bin/...`) after `uv sync --all-extras` so optional extras
#    like `mcp` and `asr` are not pruned on subsequent invocations.
uv run --no-sync alembic upgrade head
```

Now start the API and job runner using either mode:

### Option A — API + Celery worker (recommended)

```bash
# Terminal 1: FastAPI server
uv run --no-sync uvicorn video_studio.api:app --host 127.0.0.1 --port 8080

# Terminal 2: Celery worker (use `-P threads` on macOS — prefork fails on macOS)
uv run --no-sync celery -A video_studio.worker worker --loglevel=INFO -P threads --concurrency=2
```

### Option B — Single-process inline mode (`VS_CELERY_EAGER=true`)

Useful for quick local demos or acceptance runs when you do not want a second terminal (never use in production):

```bash
VS_CELERY_EAGER=true uv run --no-sync uvicorn video_studio.api:app --host 127.0.0.1 --port 8080
```

Verify readiness (must return HTTP 200 with `database`, `redis`, `storage`, and `config` all `ok`):

```bash
curl -fsS http://127.0.0.1:8080/ready
```

## 2. Provision a tenant and API key

```bash
uv run --no-sync video-studio create-tenant "My Agent Team" --plan pro
# {"tenant_id": "...", "api_key": "vs_..."}
```

Export the credentials for headless CLI and MCP calls:

```bash
export VS_API_URL="http://127.0.0.1:8080"
export VS_API_KEY="vs_..."
```

## 3. Provider configuration and spend safety

By default, `scripts/mvp_acceptance.sh` runs strictly **offline** (`MVP_LIVE=0`, zero paid provider calls) even when
`.env` contains live API keys. All paid provider keys are blanked, `VS_ENV_FILE=none` prevents `pydantic-settings` from
re-reading `.env`, provider spend caps are forced to `$0`, and the pipeline runs on free local providers:

| Stage | Offline default (`$0` spend) | Optional paid live provider (opt-in only) |
|---|---|---|
| Script | `deterministic` | OpenRouter `anthropic/claude-haiku-5.5` (`VS_OPENROUTER_API_KEY`) |
| Narration (TTS) | `espeak` (`espeak-ng`) | Fish Audio (`VS_FISH_API_KEY`) or Deepgram (`VS_DEEPGRAM_API_KEY`) |
| Stock visuals | `procedural` | Pexels (`VS_PEXELS_API_KEY`) or Pixabay (`VS_PIXABAY_API_KEY`) |

To allow paid provider calls, you must pass **all three** explicit opt-in guards:

```bash
MVP_LIVE=1 scripts/mvp_acceptance.sh --allow-spend --max-spend-usd 0.50
```

Passing `MVP_LIVE=1` without `--allow-spend` and a positive USD budget cap (capped at `$5.00`), or passing `--allow-spend`
without `MVP_LIVE=1` and a budget cap, exits `2` immediately without making any network calls. When live mode is
explicitly enabled, each provider is probed and falls back to its offline equivalent if its key is missing or returns an
error, while enforcing `VS_PROVIDER_MONTHLY_BUDGET_USD` and per-job spend caps at the requested budget.

## 4. Agent CLI + MCP workflow

Every CLI call below uses `--json --no-input` so stdout is a single valid JSON document and no command ever blocks for
interactive input:

```bash
# Preflight and discovery
video-studio --json --no-input doctor
video-studio --json --no-input voices
video-studio --json --no-input templates

# Generate a 1080x1920 narrated, captioned MP4 from a prompt
video-studio --json --no-input make "How ocean tides are shaped by the moon" --visuals stock --wait --out ./out
video-studio --json --no-input jobs show <job_id>
video-studio --json --no-input export <job_id> --preset vertical --wait --out ./export-out

# Verify output MP4 (1080x1920 H.264, AAC audio, duration > 0) and captions.srt
ffprobe -v error -show_format -show_streams -of json ./out/*/output.mp4

# Studio: upload MP4, create project, transcribe, inspect transcript, render
video-studio --json --no-input studio media add ./out/*/output.mp4 --name "MVP Upload" --folder /mvp
video-studio --json --no-input studio projects create --upload-id <upload_id> --name "MVP Project" --folder /mvp
video-studio --json --no-input studio transcribe <project_id> --model tiny.en --wait
video-studio --json --no-input studio transcript show <project_id> --format json
video-studio --json --no-input studio render start <project_id> --aspect 9:16 --caption-style pop --wait --download ./studio-out

# Dry-run estimate, creative designs (local validation + remote upload/elements/estimate), and drafts
video-studio --json --no-input estimate "How ocean tides are shaped by the moon" --visuals stock
video-studio --json --no-input creative compositions examples/creative-batch/departures.design.json
video-studio --json --no-input creative remote upload manifest.json
video-studio --json --no-input creative remote elements --library-id mvp
video-studio --json --no-input creative remote estimate render-request.json
video-studio --json --no-input drafts create "Why coral reefs glow at night"
video-studio --json --no-input drafts show <draft_id>
video-studio --json --no-input drafts edit <draft_id> --title "Why coral reefs glow"
video-studio --json --no-input drafts list
video-studio --json --no-input drafts delete <draft_id> --yes

# MCP stdio server (invoked by any MCP client)
VS_API_URL=http://127.0.0.1:8080 VS_API_KEY=vs_... uv run --no-sync video-studio-mcp
```

## 5. Run the automated MVP acceptance script

```bash
# Offline default (zero paid provider calls even when .env has live keys)
scripts/mvp_acceptance.sh

# Explicit paid opt-in with strict USD spend cap (<= 5.00 USD)
MVP_LIVE=1 scripts/mvp_acceptance.sh --allow-spend --max-spend-usd 0.50
```

CLI flags and environment knobs:

| Knob | Default | Meaning |
|---|---|---|
| `MVP_LIVE` | `0` | Must be `1` together with `--allow-spend` and `--max-spend-usd <USD>` to permit paid provider calls |
| `--allow-spend` | off | Required CLI flag to opt into paid provider calls (must be paired with `MVP_LIVE=1` and a budget cap) |
| `--max-spend-usd` / `--budget-usd` / `MVP_MAX_SPEND_USD` | unset | Explicit USD spend cap (`0 < USD <= 5.00`) enforced on live runs |
| `--offline` / `MVP_OFFLINE` | `0` | Explicit offline override (`1` forces offline providers; conflicts with `--allow-spend` / `MVP_LIVE=1`) |
| `MVP_PORT` | `18080` | Local port for the ephemeral `uvicorn` API server |
| `MVP_WORKER_MODE` | `worker` | `worker` (API + Celery `-P threads` worker) or `eager` (`VS_CELERY_EAGER=true`) |
| `MVP_PROMPT` | `"How ocean tides are shaped by the moon"` | Prompt passed to `video-studio make` |
| `MVP_STARTUP_TIMEOUT_S` | `300` | Max seconds to wait for `uvicorn` `/ready` and Celery worker startup |
| `MVP_KEEP_WORKDIR` | `0` | Set to `1` to keep the temporary artifacts/logs directory after exit |
| `VS_DATABASE_URL` | `postgresql+psycopg://video:video@127.0.0.1:55432/video_studio` | PostgreSQL connection URL |
| `VS_REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis broker/rate-limit URL |

The script starts the local stack from scratch, executes every CLI, Studio, creative/estimate, drafts, and MCP stdio
step, validates the generated MP4 with `ffprobe` and caption checks, prints a per-step `PASS`/`FAIL` table, and exits
non-zero on any failure.

## Troubleshooting

- **Celery jobs stay `queued` on macOS:** pass `-P threads` to `celery worker`. Celery's default `prefork` pool crashes
  on macOS.
- **Download links fail or point to wrong port:** ensure `VS_SIGNING_SECRET` is at least 32 characters and
  `VS_PUBLIC_BASE_URL` matches the `uvicorn` URL (e.g. `http://127.0.0.1:18080`).
- **`video-studio-mcp` or `faster_whisper` missing after `uv run`:** run `uv sync --all-extras` once, then invoke tools
  via `uv run --no-sync ...` or `.venv/bin/...` so `uv` does not strip optional extras.
- **Local tests without Modal:** export `VS_GATE_REMOTE=0`.
- **Local `creative still` / `creative render` fails with `Chromium unavailable: Playwright not found`:** local browser
  capture uses Playwright installed in `web/node_modules` (`cd web && pnpm install --frozen-lockfile`). Backend-only
  checkouts can still validate designs (`creative compositions`) and use `creative remote upload|elements|estimate`.
