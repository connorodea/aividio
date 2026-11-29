# Architecture (as built)

```
client ──HTTP──> FastAPI (api.py) ──commit──> Postgres (jobs, tenants, api_keys)
                     │ enqueue
                     v
                  Redis ──> Celery worker (worker.py -> jobs.py)
                                 │
                                 v
                  pipeline.py: research -> script -> media -> narration -> timeline -> render
                                 │ each stage writes an artifact atomically
                                 v
              <data_dir>/tenants/<tenant>/jobs/<job>/{script,media,narration,timeline}.json,
                                               output.mp4, captions.srt, verify.json
                                               (+ research.json, verification.json, description.txt
                                                for medical topics)
                                 ^
client <──signed URL── /v1/media/<HMAC token>  (tenant, job, file, expiry)
```

## Rules the code enforces

- **Timeline is the render contract.** `timeline.py` (version "1") lists every asset with sha256 and
  provenance. `render.py` reads only the timeline and those files. Visuals must tile the timeline with
  no gap or overlap; `Timeline` validation rejects unknown assets and items past the end.
- **Providers sit behind interfaces** (`providers/base.py`): `ScriptProvider`, `MediaProvider`,
  `TTSProvider`. Offline providers need no network or keys and are the test mode.
  Errors are `ProviderError(retryable=...)`; the job runner retries only retryable ones.
- **Resumable jobs.** A rerun skips stages whose artifact exists. Celery uses `acks_late` and
  `reject_on_worker_lost`, so a crashed worker's job is redelivered and resumes.
- **Cancellation** is cooperative: checked before every stage. Queued jobs cancel immediately.
- **Tenant isolation.** Every query filters by `tenant_id` from the API key; files live under the
  tenant's directory; download tokens bind tenant + job + file name + expiry.
- **Output verification.** Every render is checked with ffprobe (resolution, codecs, pixel format,
  duration within 150 ms) before the job can succeed.
- **API keys** are stored as SHA-256 hashes; the raw key is shown once at creation.

- **The director pipeline** (`director/`, docs/pipeline/PIPELINE.md) replaces the one-shot stages when it is turned on
  (`VS_PIPELINE=director`; opt-in, the default is `legacy`): brief, research, angle with three judged hooks, outline, script, critic,
  verifier, shot list, stock/AI candidates, vision QA, measured voice, word-aligned timing, assembly, final QA,
  publish. Each stage writes `<job>/director/NN_<stage>.json` and passes a gate (deterministic checks plus an LLM
  judge with a rubric) or retries with the gate's feedback; a per-job USD cap degrades judges before it is hit.
  It publishes the same files as the one-shot pipeline, so downloads, edits and exports are unchanged.

- **Medical topics are researched before they are scripted** (`research/`, docs/research/README.md). An entity
  agent names the subject; PubMed, ClinicalTrials.gov and openFDA are queried without an LLM; a synthesis agent
  writes cited claims; the script may use only those claims, a verifier agent and deterministic rules check
  every sentence, and a script that still fails after one rewrite fails the job with a user-facing reason.
  Researched timelines carry `card` items (disclaimer banner, closing sources card) drawn with a fixed look,
  independent of the template.

## Render path

1. One segment per visual clip. Stills use a frame-counted camera move sampled at fractional pixel positions. Video clips are
   cropped to the timeline canvas and looped to fill.
2. Segments are concatenated without re-encoding.
3. Captions are drawn to PNGs with Pillow (bundled DejaVu font) and overlaid with time windows.
   This needs no libass/freetype in the ffmpeg build.
4. Narration is mixed, padded and trimmed to the timeline length; final H.264/AAC, `+faststart`.
5. Optional effects (`timeline.effects`, planned per job from the template and the effects pack): a LUT grade,
   transition clips blended at scene cuts, looped textures, then captions on top; SFX and a ducked music bed
   are mixed under the narration. A missing pack file drops only that effect. See `docs/EFFECTS.md`.

The director uses the template's `(width, height)` canvas for media selection, previews and timeline assembly.
Built-in templates default to 1080×1920. A template can set a landscape canvas such as 1920×1080. Canvas dimensions
must be even for `yuv420p`.

A still defaults to a centred, eased zoom from 1.00× to 1.15×. `zoom_out` reverses it.
`push_in` and `pull_out` travel between 1.00× and 1.06×. The pans drift horizontally at 1.08×.
`parallax` adds horizontal drift to a push-in. Each frame samples the original fitted still through
FFmpeg's cubic `perspective` filter. The crop moves continuously between its first and last positions,
including at slow speeds. An explicit `none` holds the fitted still for the entire shot.

## Uploaded videos → captioned shorts

```
client ── POST /v1/uploads ── PATCH chunks (Upload-Offset) ── POST .../complete
             │ size cap, ≤5 pending          │ sniff → sandboxed ffprobe → codec/audio/length rules
             v                               v
   <data_dir>/tenants/<t>/uploads/<u>/source.part  →  .../source   (+ S3 copy with the s3 backend)

POST /v1/jobs {source_upload_id, captions} ──> worker ──> caption_pipeline.py:
   upload      ffprobe again, extract 16 kHz audio, silencedetect, subject centre   media.json, silences.json
   transcribe  Whisper word timings (language detected; filler-keeping prompt)      words.json
   cut         edit_ops.build_edl: pauses/fillers/retakes out, never inside a word  edl.json
   captions    caption_styles: pages, animation frames, hook card, zoom track       captions.json, captions.srt
   render      ONE ffmpeg pass: trim/atrim per EDL segment → concat → crop 9:16 →
               zoompan → overlay caption PNG track (concat demuxer) → loudnorm      output.mp4, timeline.json
```

- **One EDL for both streams.** Video and audio are cut with the same `trim`/`atrim` ranges, snapped to the
  source frame grid, and joined by one `concat` filter, so lips and voice stay in sync. Each join has a 12 ms
  audio fade so cuts never click.
- **Captions are images, not subtitles.** `caption_styles.rasterize` draws every visual state of the caption
  track (word pops, highlight moves, karaoke sweep steps, emoji bounces, the hook card) as full-frame transparent
  PNGs and writes an `ffconcat` list with exact durations. Identical states share one file. This needs no libass,
  like the topic pipeline's caption stills.
- **Framing.** The 9:16 crop is centred on skin-toned pixels sampled from five frames (`skin_center_x`), a
  dependency-free stand-in for face detection; with too little skin it falls back to the centre.
- **Zooms are deterministic** (`edit_ops.plan_zooms`): framing alternates 1.0/1.08 at every jump cut and the
  strongest emphasis words get an eased 1.16 punch-in, at most one per 3.5 s.
- The output's `timeline.json` describes the finished video (one visual, the caption pages) for clients; edits and
  exports of upload jobs are refused (409) because that timeline does not drive a re-render.

## Not built yet

S3 storage, usage quotas, observability/metrics, Kokoro TTS (process-isolated), word-level ASR timing,
Next.js UI, billing, publishing. See `tracker/status.json`.
