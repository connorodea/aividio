# clipsmachine (bundled clip engine)

`clipsmachine` turns a long video (local file or URL) into short vertical clips with burned-in captions. It is the
engine behind `video-studio repurpose --engine clippingpro`.

```bash
uv sync --extra clips                       # faster-whisper + yt-dlp
video-studio repurpose talk.mp4 --engine clippingpro --count 3 --min 20 --max 60
clipsmachine talk.mp4 -n 3                  # or run the engine directly
```

Pipeline: download (yt-dlp) → 16 kHz audio → Whisper word timestamps → pick moments (offline heuristic, or
`--picker llm` with any OpenAI-compatible endpoint, falling back to the heuristic) → 1080×1920 `fit` (blurred fill)
or `crop` reframe with captions composited as PNG overlays (no libass needed).

Output per source: `<out>/<id>/clips/*.mp4` with matching `<out>/<id>/subtitles/*.srt` — the layout
`video_studio.clippingpro` validates before publishing.

Feature roadmap toward OpusClip / Klap / Vizard / Submagic parity: [PARITY_TASKS.md](PARITY_TASKS.md).
