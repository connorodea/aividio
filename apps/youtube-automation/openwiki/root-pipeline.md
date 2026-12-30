# Root pipeline scripts

> Reflects `be342ae`. All are standalone CLIs at the repo root; run with the
> repo venv (`.venv/bin/python`).

## Phase A — analysis

### `video2pdf.py` — storyboard PDF
Downloads a YouTube video (yt-dlp), extracts sampled frames, detects scene
changes, aligns transcript text, and renders a PDF: page 1 metadata, then one
storyboard row per frame (`video2pdf.py:1-10`). Doubles as the shared utility
library for `format_spec.py` (download, frames, scenes, transcript, timestamps).
Flags: `--every N` sampling interval, `--scene` threshold, `--out`.

### `format_spec.py` — the channel bible
Extracts a reusable spec from a reference video → `specs/<video_id>.json`:
duration, avg scene length, scene cuts, narration WPM, total words, transcript
segments, hook text (first 30s), CTA text (last 60s), chapter beats, dominant
palette colors, cadence/pause distribution (`format_spec.py:1-16`). Output is the
`format_spec_ref` referenced by every channel config.

## Phase B — production

### `script_gen.py` — LLM narration
LLM-backed long-form script generation. Providers via `--provider` /
`SCRIPT_PROVIDER`: `claude` (Anthropic Opus, prompt-cached), `openrouter`,
`fireworks` (Fireworks AI serverless, DeepSeek V4.1 Flash default). See
[llm-providers.md](llm-providers.md). Outputs `scripts/<slug>/<base>.{md,json}`;
the JSON carries per-chapter `narration` + `broll_cues`, title, description,
tags, thumbnail concept, CTA (`script_gen.py:108-142`).

### `voice_gen.py` — TTS narration
Renders each chapter separately and concatenates with inter-paragraph silence
(ffmpeg). Providers dispatched by `narration.voice_provider`: `deepgram` (Aura,
jung-wisdom default), `elevenlabs`, `kokoro` (local ONNX), `piper` (local CLI),
`say` (macOS keyless smoke) (`voice_gen.py:1-19`). Writes `voiceovers/<slug>/<base>.mp3`
+ `<base>.timing.json` (per-chapter `start_s`/`duration_s`/`broll_cues`) — the
input that drives assembly.

### `captions_gen.py` — subtitle sidecars
Emits `.srt` + `.vtt` aligned to the narration. `--source segment` (default,
offline proportional timing from timing.json), `stt` (Deepgram word-level on the
mp3), or `whisperx` (local word-level) (`captions_gen.py:1-27`).

### `video_assemble.py` — the render
ffmpeg two-pass assembly, not per-frame Python: pre-render B-roll segments with
Ken Burns zoompan (or solid palette clips with `--dummy-broll`) → pass 1
`xfade`-concat → pass 2 `blend=screen` light-leak overlay, crossfade into end
card, `amix` narration + ducked music bed (`video_assemble.py:1-30`). Critical
gotcha: every xfade input is normalized with `settb=1/fps` because decoded h264
reports `1/15360`. Valid output: moov atom present, one h264 + one aac (+
optional mov_text subtitle) stream.

### `thumbnail_gen.py` — 1280×720 thumbnail
Text-based title-over-palette via ImageMagick (same offline approach as the end
card); `thumbnail_concept` from the script is reserved for a future image
backend (`thumbnail_gen.py:1-10`).

### `publish.py` — opt-in YouTube upload
YouTube Data API v3 per channel. Metadata from script JSON + channel config;
`guardrails.human_review_required` forces `private`; OAuth tokens cached per
channel; uploads recorded in the channel state dir so re-runs are idempotent
(`publish.py:1-18`).

## Orchestration & support

### `pipeline.py`
Runs stages 1–7 in order, each as a subprocess so failures isolate and stages
stay re-runnable. Skip flags (`--skip-spec/script/voice/video/...`), `--topic`,
`--provider`, `--niche-research`, `--caption-source`, `--dummy-broll`, opt-in
`--publish` + `--privacy` (`pipeline.py:66-88`).

### `niche_research.py`
Replaces blind `random.choice(theme)` with ranked long-tail topic angles from
YouTube's public suggest endpoint (keyless), filtering `forbidden_topics` and
the dedup window, ranked by a demand+RPM+specificity heuristic; `--pick --record`
marks a topic used (`niche_research.py:1-20`).

### `fetch_assets.py`
One-time download of free overlays (Pexels) and optional music (Pixabay) into
`assets/` (`fetch_assets.py:1-10`).
