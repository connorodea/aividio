# clip-machine roadmap

## Done
- [x] Phase 1 — core pipeline: `clipmaker.py` (yt-dlp + Pillow + ffmpeg), verified end-to-end.
- [x] Phase 2 — HTTP API (`api.py`, FastAPI, job-queue: POST/poll/download). Verified live.
- [x] Phase 3 — MCP server (`mcp_server.py`, one `create_clip` tool). Registered
      user-scope, connects clean (`claude mcp list`).
- [x] Phase 5 — Claude Code Skill (`~/.claude/skills/clip-machine/`). Registered globally.
- [x] Phase 4 — ACP support (`acp_agent.py`). Handshake verified
      (`scripts/test_acp.py`: initialize/new_session/prompt + error path).
- [x] Phase 6 — Frontend + Grok-style Clip Bot Studio (`clipbot/dashboard.html` + `/v1/clipbot/*` review/trim/approve/watchlists/handoff queue, smart 9:16 speaker & podcast split-screen crop, Deepgram Nova-3 + `faster-whisper` ASR, word-by-word captions, and `FilmFusion` / Video Studio integration).
- [x] Phase 9 — FOSS survey: surveyed open-source captioning, carousel/card generators, and social auto-posters (`clip-machine-foss-survey-2026-11-21.md`) prior to Phase 8 implementation; selected pure-Pillow + deterministic Markdown offline core and held AGPL Postiz integration behind an explicit human gate.
- [x] Phase 8 — Content flywheel (quote cards + blog drafts complete; Postiz live post gated): verbatim ASR `1080x1350` (`4:5`) & `1080x1920` (`9:16`) quote-card carousels (`clipbot/cards.py`), deterministic timestamped Markdown blog/show-notes drafts (`clipbot/blog.py`), and Studio/CLI/MCP/ACP draft review queue (`status="draft"`, `draft_only=True`, `auto_published=False`).
- [x] Phase 7 — SaaS-ification (code complete; live Hetzner/Stripe cutover gated): multi-tenant workspaces & scoped SHA-256 `cb_` API keys (`clipbot/tenants.py`, SQLite `SCHEMA_VERSION = 3`), metered `free`/`pro`/`studio` plan quotas + pure-stdlib HMAC-SHA256 Stripe billing webhook (`clipbot/billing.py`), public `/landing` page (`clipbot/landing.html`), and hardened rootless Docker/Hetzner CO deployment pack (`Dockerfile`, `compose.yaml`, `.env.example`).

## Production Cutover Gates (Human-Held)
- **Live Hetzner CO + Stripe Cutover (`CM-P7b`)**: Provision Hetzner box, set live `CLIPBOT_API_TOKEN` & `CLIPBOT_STRIPE_WEBHOOK_SECRET` in `.env`, and run `docker compose up -d --build` behind TLS reverse proxy.
- **Postiz Live Social Auto-Posting (`CM-P8.3`)**: Held pending explicit license/deployment approval; approved clips continue using Notion or signed Webhook handoff (`publish_mode="draft"|"scheduled"`).
