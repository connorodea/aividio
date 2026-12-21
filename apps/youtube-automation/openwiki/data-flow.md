# Data flow

> Reflects `be342ae`

## The canonical journey (root pipeline)

```
reference YouTube URL
  → video2pdf.py        (storyboard PDF, optional)  ┐
  → format_spec.py      → specs/<video_id>.json     ┘ Phase A: the channel bible
  → channels/<slug>/config.yml   (points at the spec; guards every stage)
  → script_gen.py       → scripts/<slug>/<base>.{md,json}    LLM narration
                            (--topic | niche_research | jev topic picker)
  → voice_gen.py        → voiceovers/<slug>/<base>.mp3 + .timing.json   TTS
  → captions_gen.py     → captions/<slug>/<base>.srt/.vtt   (segment|stt|whisperx)
  → video_assemble.py   → videos/<slug>/<base>.mp4    ffmpeg xfade+blend+amix
  → thumbnail_gen.py    → thumbnails/<slug>/<base>.jpg
  → publish.py          → YouTube upload (opt-in; human_review forces private)
```

Key flows:

- **Topic selection** (`script_gen.py:select_topic`): `--topic` wins; else
  `--topic-provider jev` (TypeSafe choice) or `--niche-research`
  (ranked long-tail angles from YouTube suggest, dedup-aware, recorded to
  `channels/<slug>/state/topics.json`); else `random.choice(theme)`.
- **Word-count enforcement**: provider returns draft → word count vs target →
  up to 2 expansion passes (see [llm-providers.md](llm-providers.md)).
- **Assembly** (`video_assemble.py`): per-chapter B-roll segments pre-rendered
  with Ken Burns zoompan → pass 1 `xfade` concat (all inputs `settb=1/fps`) →
  pass 2 light-leak screen blend + end-card crossfade + `amix` narration with
  ducked music; captions soft-muxed.

## The aividio job path (web/API)

```
web form or API  →  queue/tasks.enqueue_video(topic, channel_name, format)
                →  creates Video + Job rows (SQLAlchemy)
                →  queue/worker.JobWorker polls queued jobs
                →  runs pipeline stages, updates job progress/stage
                →  video lands in videos/ ; dashboard surfaces status
```

Web routes POST `/videos/new` (form fields `topic`, `channel_id`, `format`) →
`enqueue_video` → redirect to the video detail page (`web/routes/videos.py:60-80`).
Batch (`batch/generator.py`) queues many topics from lists/CSV/RSS the same way.

## Outbound/send paths

- **YouTube upload**: `publish.py` only (never automatic); privacy from channel
  config, `guardrails.human_review_required` forces `private`.
- **Social repurpose**: aividio `flywheel` + `services/repurpose/` (IG/TikTok/
  FB/X tokens in settings).
- **LLM/TTS/media/vision**: all third-party calls go through the service layer
  with provider keys from `.env` (never committed).
