# Agentic Director Production Mode

Owner ruling (2026-12-13): emulate how a frontier model (`anthropic/claude-opus-5.5` via OpenRouter) produces state-of-the-art faceless explainers when given an open agentic loop, swappable premium generators, sandboxed code-drawn motion graphics, and vision-based pixel taste checks.

Supports both **16:9 long-form** (`1920x1080`, 3–12 min / up to 720 s per VS-15-003 limits) and **9:16 shorts** (`1080x1920`, up to 90 s).

---

## Architecture

```
Brief + Format (16:9 | 9:16) + Channel/Style + Budget Cap
   │
   ▼
[1. Open Agentic Loop] (src/video_studio/agentic_director/engine.py)
   ├─ Dynamic Task List written & tracked by Director model (VS_AGENTIC_DIRECTOR_MODEL, default anthropic/claude-opus-5.5)
   ├─ Topic Gate (Fable a): evergreen + verifiable + no living-person likeness + knowledge-cutoff gate
   ├─ Beat Sheet + Style Frame Lock (one consistent palette, typography, lighting & seed per video/channel)
   ├─ Independent Fact-Check BEFORE Narration (Fable b): claims -> web verifier -> URL + excerpt -> pre-TTS script rewrites
   ├─ Storyboard & Media Policy (Fable c):
   │    • Code-drawn data graphics = backbone (charts, maps, counters, kinetic type; on-screen Source line)
   │    • AI illustrations/video = generic scenes ONLY, always tagged "ILLUSTRATION · AI-GENERATED"
   │    • Real people = public-domain / cleared licensed media ONLY (AI generation blocked)
   ├─ Per-Scene Narration & Audio QC (Fable d, e, f, j):
   │    • Stock synthetic voices ONLY (marketplace real-person clones blocked)
   │    • Single consistent TTS model for the whole video (defaults to paid fal-ai/gemini-tts, avoiding free-tier 10/day quota)
   │    • Whisper word timestamps + transcript-vs-script diff (catches skipped lines & TTS speaking style prompts aloud)
   │    • Per-scene pace normalize (132–158 wpm, max ±13% pitch-preserving stretch) with rescaled word timestamps + -17 LUFS
   ├─ Swappable Premium Generators (src/video_studio/agentic_director/providers.py):
   │    • Higgsfield (`HIGGSFIELD_API_KEY_ID` / `HIGGSFIELD_API_KEY_SECRET`): Nano Banana Pro + Seedance i2v
   │    • fal.ai (`FAL_KEY` / `VS_FAL_API_KEY`): Nano Banana Pro, Seedance i2v, Gemini 2.5 Pro TTS, Whisper, ElevenLabs Music
   │    • Gemini (`GEMINI_API_KEY` / `VS_GEMINI_API_KEY`): Gemini image models
   │    • Owner-only Colab GPU (`VS_COLAB_ENABLED` + `VS_COLAB_OWNER_TENANT_IDS`, commercial open models only, auto-disconnect)
   │    • Every paid call reserved/settled via `providers/budget.py` (`CostBudget`) with `provider_request_id` + commercial-license check
   ├─ Sandboxed Motion Graphics (src/video_studio/agentic_director/motion_sandbox.py):
   │    • NEVER Remotion (owner policy: build our own HTML5 Canvas / SVG / graphics renderer; Remotion imports hard-blocked)
   │    • Zero network (`connect-src 'none'`, static sanitizer rejects fetch/XHR/WebSocket/URLs/eval/fs/child_process)
   │    • Bounded CPU & wall timeout via `proc.run_bounded`
   │    • Local SSD staging when workspace resides on external USB volume (`/Volumes/...`) to prevent headless Chrome hangs (Fable j)
   ├─ Pixel Taste Checks & Bounded Retries (src/video_studio/agentic_director/vision_critic.py, Fable g):
   │    • Half-res review frames -> labeled contact sheet -> multimodal vision critic
   │    • Scores: relevance, composition, legibility, consistency, pacing, hook_strength
   │    • Detects defects (overlaps, clipped_labels, wrapped_headlines, unreadable_text_on_bright_art)
   │    • Triggers bounded regeneration / motion-code re-edit (up to 3 passes, budget-aware)
   ├─ Multi-Act Audio Mix & Publish Master (Fable f, h):
   │    • VO chain (HPF + compression + presence EQ) + distinct music bed per story act + side-chain ducking + `apad`
   │    • Procedural zero-license SFX (sub boom on reveals, ticks, whooshes) + loudnorm -14.0 LUFS / -1.2 dBTP
   │    • Publish master: H.264 High@4.2, `yuv420p`, TV range (`color_range=tv`), `bt709` tags, CRF 18, `+faststart`
   │    • Strict `ffprobe` gate REJECTS full-range (`yuvj420p` / `pc`) masters; `blackdetect` verifies 0 black frames
   ├─ Whole-Video Review (60-frame `overview.jpg` + full transcript)
   ├─ Publish Kit (`output.mp4`, 1280x720 clipping-checked `thumbnail.jpg`, `captions_en.srt`, `metadata.json` & `youtube_metadata.md` <=5000 chars, `SOURCES.md`)
   └─ Production Log + Cost Log + Honest `not_verified` List (Fable i) -> Human Approval Gate (`awaiting_approval`)
```

---

## API Endpoints (`/v1/director/runs`)

All routes require tenant authentication (`Authorization: Bearer <api-key>`) and enforce strict cross-tenant `404` isolation, format duration bounds, and per-plan spend caps (`VS_AGENTIC_DIRECTOR_MAX_USD_<PLAN>` + unified `spend.require_spend_capacity`).

| Method & Path | Purpose |
|---|---|
| `POST /v1/director/runs` | Create and run an Agentic Director production; pauses at `awaiting_approval` |
| `GET /v1/director/runs` | List this tenant's runs (`?status=...&limit=50`) |
| `GET /v1/director/runs/{run_id}` | Inspect run status, task list, style frame, budget spent, and artifact manifest |
| `GET /v1/director/runs/{run_id}/events` | Live event feed (`?after=0` JSON array, or `?stream=true` / `Accept: text/event-stream` SSE) |
| `GET /v1/director/runs/{run_id}/log` | Full structured production log (topic gate, factcheck, critiques, cost log, `not_verified`) |
| `POST /v1/director/runs/{run_id}/approve` | Record human decision (`approve`, `reject`, `revise`) — never publishes automatically |
| `GET /v1/director/runs/{run_id}/files/{filename}` | Download allowlisted publish-kit artifact (`output.mp4`, `thumbnail.jpg`, `captions_en.srt`, `metadata.json`, `youtube_metadata.md`, `SOURCES.md`, `overview.jpg`, `production_log.json`) |

---

## CLI (`video-studio director`)

```bash
video-studio director run "Why the U.S. House has been frozen at 435 seats since 1929" \
  --format 16:9 --duration 300 --style "Editorial Engraving" --budget 10 --json

video-studio director list --status awaiting_approval --json
video-studio director status <run_id> --events --json
video-studio director log <run_id> --section all --json
video-studio director approve <run_id> --decision approve --note "Verified frames & sources" --yes --json
video-studio director download <run_id> output.mp4 -o ./final.mp4 --json
```

---

## MCP Tools

Registered on `video-studio-mcp`:
- `director_run`
- `list_director_runs`
- `director_status`
- `director_events`
- `director_log`
- `director_approve`

---

## Configuration

| Environment Variable | Default | Meaning |
|---|---|---|
| `VS_AGENTIC_DIRECTOR_MODEL` | `anthropic/claude-opus-5.5` | Frontier director model via OpenRouter |
| `VS_AGENTIC_DIRECTOR_VISION_MODEL` | `anthropic/claude-opus-5.5` | Multimodal vision critic model |
| `VS_AGENTIC_DIRECTOR_MAX_USD_FREE` | `1.00` | Per-run USD cap on `free` plan |
| `VS_AGENTIC_DIRECTOR_MAX_USD_PRO` | `15.00` | Per-run USD cap on `pro` plan |
| `VS_AGENTIC_DIRECTOR_MAX_USD_BUSINESS` | `50.00` | Per-run USD cap on `business` plan |
| `VS_AGENTIC_DIRECTOR_MAX_REVIEW_PASSES` | `3` | Maximum vision-critic fix passes |
| `VS_AGENTIC_DIRECTOR_LOCAL_TMP_DIR` | *(auto local SSD)* | Local SSD staging dir for Chromium & temp render files |
| `VS_HIGGSFIELD_API_KEY_ID` / `HIGGSFIELD_API_KEY_ID` | `""` | Higgsfield API key ID (Nano Banana, Seedance) |
| `VS_HIGGSFIELD_API_KEY_SECRET` / `HIGGSFIELD_API_KEY_SECRET` | `""` | Higgsfield API secret |
| `VS_FAL_API_KEY` / `FAL_KEY` | `""` | fal.ai API key (preferred default for TTS/Whisper/Music/Images) |
| `VS_GEMINI_API_KEY` / `GEMINI_API_KEY` | `""` | Google Gemini paid image generation key |
| `VS_COLAB_ENABLED` | `false` | Owner-only Colab GPU backend gate (never multi-tenant) |
| `VS_COLAB_OWNER_TENANT_IDS` | `[]` | JSON UUID allowlist for owner-only Colab GPU runs |
