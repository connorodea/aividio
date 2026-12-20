# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A faceless YouTube production pipeline. It reverse-engineers a reference video into a reusable
"channel bible" (format spec), generates a narration script with an LLM, renders the voiceover
with TTS, and assembles the final video over stock B-roll. Publishing to YouTube is the next
unbuilt stage. The design goal is to scale horizontally: every channel is one
`channels/<slug>/config.yml`, and the same code runs for all of them.

## Setup & environment

```bash
./setup.sh                 # creates .venv (Python 3.13) and installs requirements.txt
source .venv/bin/activate  # activate before running anything
cp .env.example .env       # then fill in keys
```

Keys live in `.env` (loaded via `python-dotenv` from the repo root):
`ANTHROPIC_API_KEY` (script_gen), `DEEPGRAM_API_KEY` / `ELEVENLABS_API_KEY` (TTS, pick per channel),
`PEXELS_API_KEY` (B-roll), `PIXABAY_API_KEY` (optional, music). Missing a provider key generally
fails fast with a clear `SystemExit`, except `video_assemble.py` silently falls back to solid
palette clips when `PEXELS_API_KEY` is absent.

External binaries required on PATH: `ffmpeg` / `ffprobe`, and `magick` (ImageMagick, for the end
card). `yt-dlp` is used by the analysis stages.

## Running the pipeline

```bash
# Full run for a channel (stages 2–5):
./pipeline.py channels/jung-wisdom/config.yml --topic "the shadow and the unlived life" --dummy-broll

# Scale across channels (the nightly job):
for cfg in channels/*/config.yml; do ./pipeline.py "$cfg"; done
```

`pipeline.py` shells out to each stage as a separate subprocess so failures isolate and every
stage is independently re-runnable. Re-run only part of the chain with skip flags — they reuse the
most recent on-disk artifact for the skipped stages:
`--skip-spec`, `--skip-script`, `--skip-voice`, `--skip-video`.

Each stage can also be run directly (useful for debugging one step):

```bash
./video2pdf.py <youtube_url> --every 8 --scene 0.10        # 1. storyboard PDF (analysis)
./format_spec.py <youtube_url>                             # 2. specs/<video_id>.json
./script_gen.py channels/<slug>/config.yml --topic "..." --provider fireworks
./voice_gen.py scripts/<slug>/<base>.json --config channels/<slug>/config.yml   # 4. mp3 + timing.json
./video_assemble.py voiceovers/<slug>/<base>.mp3 --config channels/<slug>/config.yml \
    --timing voiceovers/<slug>/<base>.timing.json --dummy-broll                  # 5. videos/<slug>/<base>.mp4
./fetch_assets.py --overlays --music                       # one-time: populate assets/
```

## Tests / lint / build

There is **no CI step** — run gates locally before committing:

```bash
# Root scripts suite (coverage gate: 85%):
.venv/bin/python -m pytest                      # testpaths = tests/, cov in pyproject

# AIVIDIO app suite:
(cd aividio && ../.venv/bin/python -m pytest)   # 149 tests, no coverage gate

# Lint (aividio has ruff/mypy config; root scripts have none — default rules only):
.venv/bin/ruff check aividio/src aividio/tests
.venv/bin/mypy --config-file aividio/pyproject.toml --python-version 3.12 \
    aividio/src/aividio/<changed modules>       # app-wide mypy is env-blocked (missing stubs)
```

For `video_assemble.py` specifically, a full-length (~25 min) render still takes minutes, so the
fast iteration loop is to point `--timing` at a **truncated `timing.json`** (1–2 chapters) to get
a ~10–15s clip in a few seconds, then validate with `ffprobe`:

```bash
ffprobe -v error -show_entries format=duration:stream=codec_type,codec_name <out.mp4>
```

A valid output has `moov atom` present (no "moov atom not found"), one h264 + one aac stream.

## Architecture (the big picture)

**Two phases, one chain of independent CLI scripts.** Stages don't import each other (except the
utility-library case below); they hand off via files on disk, so the contract between stages is the
file layout, not function signatures.

- **Phase A — reverse-engineer a reference video** → `video2pdf.py`, `format_spec.py`.
  `video2pdf.py` doubles as the shared utility library: `format_spec.py` imports its YouTube
  download, frame extraction, scene-change detection, transcript, and timestamp helpers. Changing
  those functions affects both. `format_spec.py` emits `specs/<video_id>.json` — WPM, scene length,
  palette, hook/CTA text, chapter beats, cadence — the reusable "channel bible."
- **Phase B — production** → `script_gen.py` → `voice_gen.py` → `video_assemble.py` → (publish, not
  built). `pipeline.py` orchestrates it.

**File-handoff convention (the real inter-stage API).** Artifacts are keyed by a base filename
`<YYYYMMDD>_<slug>_<topic>`:
- `specs/<video_id>.json` (format spec, referenced by `config.format_spec_ref`)
- `scripts/<slug>/<base>.{md,json}` — the `.json` has per-chapter `narration` + `broll_cues`
- `voiceovers/<slug>/<base>.mp3` + `<base>.timing.json` — timing.json holds per-chapter
  `start_s` / `duration_s` / `broll_cues`, and **is the input that drives `video_assemble`**
- `videos/<slug>/<base>.mp4` — final render
- `channels/<slug>/state/` — generated; tracks used topics + publish history for dedup

**Channels are config, not code.** `channels/<slug>/config.yml` drives every stage: TTS
provider + locked voice id, palette + B-roll query seeds, scene length, end-card text/duration,
publishing privacy/tags, and guardrails. Adding a channel = adding a directory; no code changes.
See `jung-wisdom/config.yml` for the reference shape (`channel.slug` must match the dir name).

**`script_gen.py`** is LLM-backed long-form generation with prompt caching for the channel
bible + format spec. Three text providers, selected via `--provider` / `SCRIPT_PROVIDER`:
`claude` (Anthropic Opus, default), `openrouter` (OpenAI-compatible), and `fireworks`
(Fireworks AI serverless — DeepSeek V4.1 Flash by default; key `FIREWORKS_API_KEY`, model
overridable via `FIREWORKS_MODEL`). The OpenAI-compatible providers run a word-count
enforcement loop: under-length drafts (common with cheap/fast models) are sent back for up
to two expansion passes until narration lands within 90% of the channel's WPM × minutes
target. `pipeline.py --provider` and `filmfusion production run --provider` pass the choice
through.

**`voice_gen.py`** is multi-provider TTS dispatched by `narration.voice_provider`:
`deepgram` (Aura, the jung-wisdom default), `elevenlabs`, `kokoro` (local ONNX), `piper` (local
CLI), and `say` (macOS, for keyless smoke tests). It renders each chapter separately, concatenates
with configurable inter-paragraph silence via ffmpeg, and writes the `timing.json` that
`video_assemble` consumes.

**`video_assemble.py`** is **ffmpeg-based, not Movis** — Movis composited every frame in Python
(~2.5 fps → ~5 h for a 25-min video, so renders never finished). It now does a two-pass ffmpeg
assembly: pre-render each B-roll segment with a Ken Burns zoompan (raw `ff()` calls, since the
`zoompan`/`noise` expressions are clearer as literal strings) → pass 1 `xfade`-concat the segments
into a video-only body → pass 2 screen-blend the looped light-leak overlay, crossfade into the
faded end card, and `amix` narration (1.0) + looped music bed (0.18). The multi-input assembly
graph is built with **`ffmpeg-python`** for readability. Critical gotcha encoded in the code:
`xfade` requires every input to share a timebase, so each xfade input is normalized with
`settb=1/fps` (decoded h264 reports `1/15360`, which mismatches image/lavfi `1/30`); the leak blend
uses `shortest=1` so the infinitely-looped overlay doesn't extend the body. The CLI/config/timing
contract is fixed — `pipeline.py` depends on it, so preserve the argument shape when editing.

## Policy guardrails (intentional, don't strip)

Defenses against YouTube's mass-AI-content demonetization are baked in and should be preserved:
per-channel **locked** voice + palette (videos within a channel look like one show, across
channels look unrelated), topic dedup via `channels/<slug>/state/` with
`duplicate_topic_block_days`, and `guardrails.human_review_required` which keeps publishes
`private` until a human flips it. B-roll comes only from license-safe sources (Pexels/Pixabay/owned).
