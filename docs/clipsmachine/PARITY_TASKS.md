# ClipsMachine — Parity Roadmap

Goal: reach feature parity with the AI clipping tools referenced in the target
videos — **OpusClip, Klap, Vizard, Submagic, CapCut** — and post autonomously to
the PodcastClippings channel.

Source analysis: transcripts + descriptions of the two reference videos named
these five tools most often (Submagic 33, OpusClip 32, Vizard 24, CapCut 24,
Klap 18).

## Where we are (done)

- [x] Core pipeline: download → transcribe (Whisper) → pick moments → vertical clip
- [x] Heuristic moment picker (no API key), tuned weights (PR #1)
- [x] 9:16 reframe: `fit` (whole frame on blurred fill) + `crop` (PR #2)
- [x] Burned-in SRT captions (PNG overlay, works on any ffmpeg)

## Feature map: their tool → our task

| Their feature | Seen in | Our task |
|---|---|---|
| Animated word-by-word captions | Submagic, CapCut | **T1** |
| Virality score + ranked clips | OpusClip, Klap, Vizard | **T2** |
| AI title / hook / description / hashtags | OpusClip, Klap | **T3** |
| Auto-post + schedule to the channel | OpusClip, Vizard | **T4** |
| Autonomous daily runner (find→clip→post) | — (our goal) | **T5** |
| Active-speaker auto-reframe | OpusClip, Klap | **T6** |
| Caption templates / styles | Submagic | **T7** |
| B-roll, emojis, zoom, SFX | Submagic | **T8** |

## Tasks (execute in order)

### T1 — Animated word-level captions  🚧 IN PROGRESS
Highlight each word as it is spoken (karaoke style), the Submagic signature look.
Word-grouping (`subtitles.clip_word_groups`) and per-word highlight rendering
(`captions.render_word_overlays`) are done and behind `--captions animated`.
**Known perf bug:** one PNG input + overlay stage per word makes the ffmpeg
filtergraph too slow (render timed out). Fix: pre-composite a single transparent
caption track (image sequence → one alpha video) and overlay it once. Until then
`simple` captions are the default so the tool stays fast.

### T2 — Virality scoring + ranked output
Turn the picker's internal score into a 0–100 "virality" number per clip, write a
`clips.json` manifest (rank, score, reason, title), and name files by rank.

### T3 — AI title / hook / description / hashtags
Generate a punchy title + YT description + hashtags per clip. LLM when configured
(Ollama/OpenRouter), heuristic fallback. Written into the manifest + a `.txt`
sidecar per clip for posting.

### T4 — YouTube upload module (`--post`)
Upload a finished clip as a Short via YouTube Data API v3 (`youtube.upload`).
Connor does a one-time Google OAuth in his browser (cannot be automated for him).
Quota-aware (~6 uploads/day). Dry-run by default.

### T5 — Autonomous daily runner
`clipsmachine-auto`: find trending podcast videos → clip top N → caption → title →
post to the channel, deduped, quota-capped, logged. Schedulable (cron/launchd).

### T6 — Active-speaker auto-reframe
Detect the speaking face per moment and keep it framed (vs. static fit/crop).
Heavier (face + voice-activity detection). Reuse code from `reference/video-studio`
and `opensource-clipping` where possible.

### T7 — Caption templates
Named styles (font, size, color, position, highlight color) selectable per run.

### T8 — B-roll / emoji / zoom / SFX
Lower priority polish toward full Submagic parity.

## Constraints
- Copyright: clipping third-party podcasts risks Content ID claims/strikes
  (Connor accepted this).
- Auto-post needs Connor's Google OAuth — his one-time manual step.
- `reference/video-studio` and `opensource-clipping` are local reuse sources
  (gitignored, not part of this repo).
