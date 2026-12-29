# YoutubeAutomation-v2 (existing repo map)

Source: `scratchpad/repos/YoutubeAutomation-v2` (read-only review, no builds or runs).

## Summary and maturity

Faceless YouTube pipeline with two layers: a file-based root engine (`pipeline.py` plus stage scripts) that is the working core, and an embedded `aividio/` SaaS-style app (CLI, FastAPI dashboard, queues, billing). Maturity: **working** for the root engine (CI runs root pytest on push and PR, 85% coverage gate; a Sept 2026 audit reports 243 tests / 91% coverage, and I count about 205 test functions statically); **prototype / not production** for the aividio web product (dashboard has no auth, insecure JWT defaults, no API tests, no CI). Git: single commit `8b0cdcf` (fresh-history import, 2026-11-18), working tree clean. **v2 vs v1:** the trees are identical except `PROVENANCE.md`. v2 is a fresh-history snapshot of v1 (`YoutubeAutomation` @ `dc5941f`), and the README is unchanged. So v2 adds no functionality, only clean history and provenance notes.

## Stage map

| Stage | Files / entry point | Status |
|---|---|---|
| 1. Discover | `niche_research.py` (YouTube suggest, keyless); `competitor_mine.py` (outliers by views/day, via Monid); `topic_demand.py` (Google Trends); `audience_signals.py`; `cohort_spec.py` | partial (paid bits need Monid CLI) |
| 2. Reverse-engineer | `video2pdf.py` (frames, transcript, PDF); `format_spec.py`; `cohort_spec.py` (N-video distributions) | done |
| 3. Script | `script_gen.py --provider claude\|openrouter\|fireworks` (word-count enforcement loop) | done |
| 4. Visuals | `broll_plan.py`, `fetch_assets.py`, `video_assemble.py` (Pexels, Pixabay, palette fallback); `thumbnail_variants.py` (AI backgrounds via Monid/minimax) | done for B-roll; AI scene images only in aividio `services/imagegen` |
| 5. Voice | `voice_gen.py` (Deepgram Aura default, ElevenLabs, Kokoro, Piper, say) | done |
| 6. Assemble | `video_assemble.py` (ffmpeg Ken Burns, xfade, overlays, ducked music); `captions_gen.py` (srt/vtt, Deepgram STT); `thumbnail_gen.py` (ImageMagick) | done, 16:9 1920x1080 only in root |
| 7. Publish | `publish.py` (YouTube Data API v3, private by default, human_review guardrail); `pipeline.py --publish` | done; no scheduler |
| 8. Orchestrate | `pipeline.py` (CLI, skip flags, opt-in intelligence flags); `aividio` Typer CLI + `filmfusion` alias, FastAPI dashboard, RQ-style worker; `apps/aividio-orchestrator` (lanes MCP, Hermes brain on a 2-min systemd timer, Modal/VPS/Mac adapters) | partial: no cron/Modal scheduler for root; dashboard unauthenticated |

Shorts: root engine is landscape only. `aividio/src/aividio/video/formats.py` defines `landscape` 1920x1080, `portrait` and `short` 1080x1920.

## Supported formats, niches, styles (as coded)

- Formats: 16:9 long-form (root, ~45 min target); 9:16 portrait and shorts (aividio only).
- Niches: channel configs exist for `jung-wisdom` (depth psychology, ~134 wpm) and `e2e-test`. `aividio/channel_profiles/` has default (educational listicle), podcastclippings, spiritrising.
- Styles: Ken Burns, xfade and chapter-cut transitions, film-matte and light-leak overlays, caption templates (`bold_centered`, `shorts_energy`, etc.), ambient music.

## External services and env var NAMES

- LLM: `ANTHROPIC_API_KEY` (Claude Opus 4.7 default), `OPENROUTER_API_KEY`, `FIREWORKS_API_KEY`, `OPENAI_API_KEY`; aividio: `AIVIDIO_*` equivalents.
- TTS: `DEEPGRAM_API_KEY`, `ELEVENLABS_API_KEY`, `KOKORO_MODEL`, `KOKORO_VOICES`; aividio also uses `AIVIDIO_REPLICATE_API_TOKEN`, `FAL_KEY`.
- Media: `PEXELS_API_KEY`, `PIXABAY_API_KEY`.
- Image/video gen (aividio): `FAL_KEY`, `AIVIDIO_REPLICATE_API_TOKEN`, `AIVIDIO_OPENAI_API_KEY`.
- Paid data: Monid CLI (`MONID_BIN`, `MONID_DISABLED`), no key in env.
- YouTube: `YOUTUBE_CLIENT_SECRETS`, per-channel OAuth tokens in `channels/*/state/`.
- Stripe/email/social (aividio): `AIVIDIO_STRIPE_*`, `AIVIDIO_RESEND_API_KEY`, `AIVIDIO_SMTP_*`, `AIVIDIO_INSTAGRAM_*`, `AIVIDIO_TIKTOK_ACCESS_TOKEN`, `AIVIDIO_JWT_SECRET`, `AIVIDIO_SECRET_KEY`.
- Orchestrator: `LANES_MCP_CONFIG`, OpenRouter key for the brain (DeepSeek v4.1 Flash).
- Binaries: `ffmpeg`, `ffprobe`, `magick`, `yt-dlp`.

## How to run one video (from docs)

```bash
./setup.sh && source .venv/bin/activate
cp .env.example .env   # then fill keys, never commit
./pipeline.py channels/jung-wisdom/config.yml \
  --topic "the shadow and the unlived life" --dummy-broll
# add --publish --privacy unlisted to upload (guardrail keeps it private otherwise)
```

## Gaps for "discover outliers -> reverse-engineer -> many formats"

1. Discovery is a paid, per-channel Monid dependency. There is no free, scheduled outlier crawler, and `apps/faceless-scout` is a README only.
2. Reverse-engineering handles one or a few videos per run but has no queue or batch ingestion from discovery results.
3. No shorts/9:16 path in the root engine. Port `aividio` portrait/short formats or add a render profile.
4. No scheduler (README next-step 5 is open). Nightly loop is a manual `for cfg in channels/*/config.yml` example.
5. Two overlapping engines (root scripts and aividio pipeline). Consolidation doc says root is canonical, but aividio has the richer queue, API and effects code.
6. aividio has no CI, dashboard has no auth, and billing limits are unenforced. Fix before exposing it.
7. Orchestrator relies on OpenRouter credit and a paused cron job (ORCH-002 note). 8 of 20 tasks in `TASKS.yaml` are blocked.
8. Unpinned git dependency `jev-ultrafast` in `aividio/pyproject.toml`.
