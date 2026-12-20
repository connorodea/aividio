# Architecture

> Reflects `be342ae`

## The big picture: two phases, one chain of independent CLI scripts

Root-level scripts do the actual production work; they never import each other
(except `format_spec.py` → `video2pdf.py` as a utility library). Stages hand off
**files on disk**, so the inter-stage API is the file layout, not function
signatures (`CLAUDE.md`).

- **Phase A — reverse-engineer a reference video** → `video2pdf.py` (storyboard
  PDF) and `format_spec.py` (channel bible). `format_spec.py` imports YouTube
  download, frame extraction, scene detection, transcript and timestamp helpers
  from `video2pdf.py` (`format_spec.py:18-24`); changing those affects both.
- **Phase B — production** → `script_gen.py` → `voice_gen.py` → `captions_gen.py`
  → `video_assemble.py` → `thumbnail_gen.py` → `publish.py`, orchestrated by
  `pipeline.py` (`pipeline.py:1-27`).

## The file-handoff contract (the real API)

Artifacts keyed by `<YYYYMMDD>_<slug>_<topic>`:

| Artifact | Produced by | Consumed by |
| --- | --- | --- |
| `specs/<video_id>.json` | `format_spec.py` | `script_gen.py` (via `config.format_spec_ref`) |
| `scripts/<slug>/<base>.{md,json}` | `script_gen.py` | `voice_gen.py`, `captions_gen.py`, `thumbnail_gen.py`, `publish.py` |
| `voiceovers/<slug>/<base>.mp3` + `.timing.json` | `voice_gen.py` | `captions_gen.py`, `video_assemble.py` (timing.json drives it) |
| `captions/<slug>/<base>.srt/.vtt` | `captions_gen.py` | soft-muxed by `video_assemble.py` |
| `videos/<slug>/<base>.mp4` | `video_assemble.py` | `publish.py` |
| `thumbnails/<slug>/<base>.jpg` | `thumbnail_gen.py` | `publish.py` |
| `channels/<slug>/state/` | dedup/publish bookkeeping | `niche_research.py`, `publish.py`, `script_gen.py` |

## Channels are config, not code

`channels/<slug>/config.yml` drives every stage: TTS provider + locked voice id,
palette + B-roll query seeds, scene length, WPM target, end card, publishing
privacy/tags, guardrails (`channels/jung-wisdom/config.yml` is the reference
shape; `channel.slug` must match the dir name). Adding a channel = adding a
directory.

## The aividio application layer

A Typer/Rich CLI + FastAPI app wrapping the pipeline (`docs/CONSOLIDATION.md`):

- `aividio/src/aividio/cli/` — command groups (`production` wraps the root
  pipeline; `generate`, `batch`, `content`, `agent`, `serve`...), plus
  `shell.py` (interactive REPL) and `theme.py` (design tokens).
- `aividio/src/aividio/web/` — FastAPI dashboard: routes + Jinja2 templates
  (OLED design system, HTMX + Alpine).
- `aividio/src/aividio/api/v1/` — JSON REST API (API-key auth).
- `aividio/src/aividio/services/` — scriptgen providers, `llm.py` (provider
  factory), TTS, stock media, etc.
- `aividio/src/aividio/queue/` — job worker + scheduler over SQLAlchemy models.
- `aividio/src/aividio/db/`, `models/` — SQLAlchemy repos + models.

One production system, not two: the aividio `production` group shells out to the
root scripts rather than duplicating them (`cli/production.py:1-10`).

## Determinism & policy guardrails (intentional, don't strip)

Per-channel **locked** voice + palette (videos within a channel look like one
show; across channels, unrelated), topic dedup via `channels/<slug>/state/` with
`duplicate_topic_block_days`, and `guardrails.human_review_required` forcing
publishes to stay `private` until a human flips them. B-roll comes only from
license-safe sources (Pexels/Pixabay/owned) (`CLAUDE.md`).

## Render architecture note

`video_assemble.py` is **ffmpeg-based, not Movis** — Movis composited per-frame
in Python (~2.5 fps) and never finished long renders. The ffmpeg design is a
two-pass assembly with `xfade` concat + `blend=screen` overlay + `amix`
(`video_assemble.py:1-30`). Gotcha: `xfade` needs a shared timebase, so every
input is normalized with `settb=1/fps`.
