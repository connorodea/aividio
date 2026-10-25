# Architecture (as built)

```
client ──HTTP──> FastAPI (api.py) ──commit──> Postgres (jobs, tenants, api_keys)
                     │ enqueue
                     v
                  Redis ──> Celery worker (worker.py -> jobs.py)
                                 │
                                 v
                  pipeline.py: script -> media -> narration -> timeline -> render
                                 │ each stage writes an artifact atomically
                                 v
              <data_dir>/tenants/<tenant>/jobs/<job>/{script,media,narration,timeline}.json,
                                               output.mp4, captions.srt, verify.json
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

## Render path

1. One segment per visual clip: images get a zoom (zoompan) at exact frame counts; videos are
   cropped to portrait and looped to fill.
2. Segments are concatenated without re-encoding.
3. Captions are drawn to PNGs with Pillow (bundled DejaVu font) and overlaid with time windows.
   This needs no libass/freetype in the ffmpeg build.
4. Narration is mixed, padded and trimmed to the timeline length; final H.264/AAC, `+faststart`.
5. Optional effects (`timeline.effects`, planned per job from the template and the effects pack): a LUT grade,
   transition clips blended at scene cuts, looped textures, then captions on top; SFX and a ducked music bed
   are mixed under the narration. A missing pack file drops only that effect. See `docs/EFFECTS.md`.

## Not built yet

S3 storage, usage quotas, observability/metrics, Kokoro TTS (process-isolated), word-level ASR timing,
Next.js UI, billing, publishing. See `tracker/status.json`.
