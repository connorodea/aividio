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
   ├─ Independent Fact-Check BEFORE Narration (src/video_studio/agentic_director/factcheck.py, Fable b):
   │    • Live `IndependentFactChecker` gathers real evidence via `video_studio.research` (OpenAlex, Crossref, VS-12-005 SSRF-safe `ApprovedWebPageAdapter`)
   │    • Independent OpenRouter LLM verifier on the app key produces per-claim verdict + grounded URL + excerpt, rejects hallucinated URLs, and rewrites beats BEFORE narration
   ├─ Storyboard & Media Policy (Fable c):
   │    • Code-drawn data graphics = backbone (charts, maps, counters, kinetic type; on-screen Source line)
   │    • AI illustrations/video = generic scenes ONLY, always tagged "ILLUSTRATION · AI-GENERATED"
   │    • Real people = public-domain / cleared licensed media ONLY (AI generation blocked)
   ├─ Per-Scene Live Narration & Audio QC (src/video_studio/agentic_director/live_audio.py + audio_qc.py, Fable d, e, f, j):
   │    • Stock synthetic voices ONLY (marketplace real-person clones blocked)
   │    • Single consistent TTS model for the whole video: paid `fal-ai/gemini-tts:gemini-2.5-pro-tts` default (`style_instructions` sent in its own field, never spoken), or existing Fish Audio (`fish_audio:s2-pro`), Deepgram Aura (`deepgram:aura-2-thalia-en`), and paid Gemini (`gemini:gemini-2.5-pro-tts`) providers; unwraps double-wrapped WAVs
   │    • Whisper word timestamps (`fal-ai/whisper` or existing local `video_studio.align.WhisperAligner`) + transcript-vs-script diff triggering bounded rerecording on skipped words or leaked style prompts
   │    • Per-scene pace normalize (132–158 wpm, max ±13% pitch-preserving stretch) with rescaled word timestamps + -17 LUFS
   │    • Every paid TTS, ASR, music, and fact-check call reserved/settled in `CostBudget` with `provider_request_id`
   ├─ Swappable Premium Generators (src/video_studio/agentic_director/providers.py):
   │    • Higgsfield (`HIGGSFIELD_API_KEY_ID` / `HIGGSFIELD_API_KEY_SECRET`): Nano Banana Pro + Seedance i2v
   │    • fal.ai (`FAL_KEY` / `VS_FAL_API_KEY`): Nano Banana Pro, Seedance i2v, Gemini 2.5 Pro TTS, Whisper, ElevenLabs Music
   │    • Gemini (`GEMINI_API_KEY` / `VS_GEMINI_API_KEY`): Gemini image models
   │    • Owner-only Colab GPU (`VS_COLAB_ENABLED` + `VS_COLAB_OWNER_TENANT_IDS`, commercial open models only, auto-disconnect)
   │    • Every paid call reserved/settled via `providers/budget.py` (`CostBudget`) with `provider_request_id` + commercial-license check
   ├─ Sandboxed Motion Graphics (src/video_studio/agentic_director/motion_sandbox.py + _chromium_capture.py):
   │    • NEVER Remotion (owner policy: build our own HTML5 Canvas / SVG + JS `frame(t, api)` runtime with word-cue timestamps; Remotion imports hard-blocked)
   │    • Real frame-by-frame headless Chromium execution over CDP `--remote-debugging-pipe` -> PNG frames -> ffmpeg (`VS_AGENTIC_DIRECTOR_RENDERER=chromium|pillow|auto`, defaults to `chromium` when Playwright/Chromium is installed; Pillow remains the offline/test fallback)
   │    • Zero network (`connect-src 'none'`, Chromium `--host-resolver-rules=MAP * ~NOTFOUND`, static sanitizer rejects fetch/XHR/WebSocket/URLs/eval/fs/child_process/`</script`)
   │    • Bounded CPU & wall timeout via `proc.run_bounded`
   │    • Local SSD staging when workspace or Playwright Chromium resides on an external USB volume (`/Volumes/...`) to prevent headless Chrome hangs (Fable j)
   ├─ Pixel Taste Checks & Bounded Retries (src/video_studio/agentic_director/vision_critic.py, Fable g):
   │    • Half-res review frames -> labeled contact sheet -> real `OpenRouterVisionCritic` (contact sheet + scene keyframes)
   │    • Scores: relevance, composition, legibility, consistency, pacing, hook_strength
   │    • Detects defects (overlaps, clipped_labels, wrapped_headlines, unreadable_text_on_bright_art)
   │    • Triggers bounded `refine_scene` -> `write_motion_code` / prompt rewrite + re-render (up to 3 passes, budget-aware)
   ├─ Multi-Act Audio Mix & Publish Master (Fable f, h):
   │    • Distinct act-based music beds via paid `fal-ai/elevenlabs/music` (commercial license recorded) with bundled CC0 1.0 (`ambient-pulse.m4a`) fallback (`--music auto|fal|cc0|off`)
   │    • VO chain (HPF + compression + presence EQ) + side-chain ducking + `apad` + procedural zero-license SFX -> loudnorm -14.0 LUFS / -1.2 dBTP via the unified `video_studio.audio_polish` mix path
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
  --format 16:9 --duration 300 --style "Editorial Engraving" --budget 10 \
  --voice-model fal-ai/gemini-tts:gemini-2.5-pro-tts --voice Charon --music auto --json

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
| `VS_AGENTIC_DIRECTOR_RENDERER` | `auto` | Motion renderer backend: `chromium` (headless Chromium frame-by-frame), `pillow` (offline/test fallback), or `auto` (`chromium` when Playwright/Chromium is installed; `pillow` for offline fixtures) |

## Standalone In-Process Live Runner

Run the engine directly against real providers without starting the HTTP server:

```bash
uv run python scripts/director_live_run.py \
  --brief "Why the U.S. House has been frozen at 435 seats since 1929" \
  --format 16:9 --duration 180 --budget 15 \
  --voice-model fal-ai/gemini-tts:gemini-2.5-pro-tts --voice Charon --music auto \
  --out-dir ./var/director-live-run
```
| `VS_HIGGSFIELD_API_KEY_ID` / `HIGGSFIELD_API_KEY_ID` | `""` | Higgsfield API key ID (Nano Banana, Seedance) |
| `VS_HIGGSFIELD_API_KEY_SECRET` / `HIGGSFIELD_API_KEY_SECRET` | `""` | Higgsfield API secret |
| `VS_FAL_API_KEY` / `FAL_KEY` | `""` | fal.ai API key (preferred default for TTS/Whisper/Music/Images) |
| `VS_GEMINI_API_KEY` / `GEMINI_API_KEY` | `""` | Google Gemini paid image generation key |
| `VS_COLAB_ENABLED` | `false` | Owner-only Colab GPU backend gate (never multi-tenant) |
| `VS_COLAB_OWNER_TENANT_IDS` | `[]` | JSON UUID allowlist for owner-only Colab GPU runs |
