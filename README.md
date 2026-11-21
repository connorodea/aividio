# clip-machine + Grok-style Clip Bot Studio

Turn long recordings (podcasts, interviews, talks, streams) or YouTube links into **vertical 9:16 (1080×1920) short clips**, **4:5 & 9:16 verbatim quote-card carousels**, and **timestamped Markdown show-notes/blog drafts**—complete with word-by-word animated captions, smart speaker/split-screen framing, virality scoring, QA guardrails, **multi-tenant `cb_` API keys**, and a **draft-first review queue**.

Preserves the original manual quote-card clipper (`clipmaker.py`, `POST /clips`, MCP `create_clip`) while adding the full multi-bot **Clip Bot** engine (`clipbot/`, `clipbot_cli.py`, `/v1/clipbot/*`, `/landing`, Web Studio Dashboard, MCP tools, and ACP mode).

## Guardrails (Default Behavior)

- **Verbatim grounding**: Quotes, words, speaker labels, and timestamps across MP4 clips, carousel PNGs, and blog drafts come strictly from the ASR word stream—never invented.
- **Sentence-aligned 20–90s single-idea clips**: Cuts snap cleanly to sentence starts and terminal punctuation.
- **Draft-only by default**: Clips, quote cards, and blog posts always land in `status="draft"` (`draft_only=True`, `auto_published=False`); source recordings are never deleted and content is never auto-published without explicit approval.
- **Strict multi-tenant isolation**: Scoped `cb_` API keys authenticate via SHA-256 + constant-time verification and isolate drafts, flywheels, watchlists, and job queues per workspace (`404` across tenants).

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Optional local ASR (zero per-minute cost):
# .venv/bin/pip install faster-whisper
```

Requires `ffmpeg`, `ffprobe`, and `yt-dlp` on `PATH`.
Set `DEEPGRAM_API_KEY` for Deepgram Nova-3 word-timed transcription + diarization, or use local `faster-whisper` / `.srt` sidecars at `$0` API cost.

## Usage — Clip Bot CLI & Content Flywheel

```bash
# 1. Run full multi-bot pipeline on a YouTube URL or local recording
.venv/bin/python clipbot_cli.py run "https://youtu.be/VIDEO_ID" \
  --asr auto --layout auto --caption-style pop --min-seconds 20 --max-seconds 90

# 2. List, trim, generate Phase 8 Content Flywheel (4:5 + 9:16 PNGs + blog draft), approve, and hand off
.venv/bin/python clipbot_cli.py drafts --status draft
.venv/bin/python clipbot_cli.py flywheel <draft_id> --formats 1080x1350,1080x1920
.venv/bin/python clipbot_cli.py trim <draft_id> --start 12.4 --end 48.9
.venv/bin/python clipbot_cli.py review <draft_id> approved
.venv/bin/python clipbot_cli.py handoff <draft_id> --target notion --notion-db <db_id>

# 3. 24/7 Watchlists & Routines
.venv/bin/python clipbot_cli.py watchlists add --name "Founder Cast" --type podcast_rss --url "https://..."
.venv/bin/python clipbot_cli.py watchlists poll
.venv/bin/python clipbot_cli.py watchlists daemon --tick-seconds 60

# 4. Launch Web Studio Dashboard (/), Public SaaS Landing (/landing), & HTTP API
.venv/bin/python clipbot_cli.py serve --port 8000
```

## Multi-Tenant SaaS API & Billing (`CM-P7b`)

- **Public Landing Page**: `GET /landing` (unauthenticated SaaS overview, Free/Pro/Studio pricing, quickstart)
- **Workspaces & Scoped Keys**:
  - `POST /v1/clipbot/tenants` — Admin-only (`CLIPBOT_API_TOKEN`) workspace provisioning + initial `cb_<random>` API key
  - `GET /v1/clipbot/account` — Workspace plan (`free`: `600s/mo`, `pro`: `7200s/mo`, `studio`: `36000s/mo`), usage, remaining clip seconds, and active keys
  - `POST /v1/clipbot/keys` & `DELETE /v1/clipbot/keys/{key_id}` — Create and revoke workspace `cb_` keys
  - Admin callers can scope requests to any workspace via `X-Tenant-ID: <tenant_id>`.
- **Stripe Billing Webhook**:
  - `POST /v1/clipbot/billing/webhook` — Pure-stdlib HMAC-SHA256 `Stripe-Signature` verification (`300s` replay window, `1 MiB` body cap, `CLIPBOT_STRIPE_WEBHOOK_SECRET`), idempotently processing `checkout.session.completed`, `customer.subscription.updated`, and `customer.subscription.deleted` via SQLite `stripe_events`.

## Self-Hosting / Hetzner CO Deployment

```bash
cp .env.example .env
# Edit .env to set CLIPBOT_API_TOKEN and optional CLIPBOT_STRIPE_WEBHOOK_SECRET
docker compose up -d --build
curl -fsS http://127.0.0.1:8090/healthz
```

Runs non-root (`clipbot:clipbot`), bound to `127.0.0.1:8090:8000`, with persistent `clipbot_data:/data`, `read_only: true`, `tmpfs: [/tmp]`, and `cap_drop: [ALL]`.

## Usage — Legacy Quote-Card CLI

```bash
.venv/bin/python clipmaker.py \
  --url "https://youtu.be/VIDEO_ID" \
  --start 0:12 --end 0:33 \
  --hashtags "#Entrepreneurship #Leadership #StartupLife" \
  --quote "Anyone who wants to make more than they take, has my respect" \
  --highlight respect \
  --output out.mp4
```

## MCP & ACP

- **MCP (`mcp_server.py`)**: Exposes `create_clip`, `clipbot_run`, `clipbot_list_drafts`, `clipbot_review_draft`, `clipbot_trim_draft`, `clipbot_handoff_draft`, `generate_clipbot_flywheel`, and `clipbot_manage_watchlist`.
- **ACP (`acp_agent.py`)**: Supports legacy manual prompts, `mode: clipbot`, and `mode: flywheel` (`draft_id: ...`).
