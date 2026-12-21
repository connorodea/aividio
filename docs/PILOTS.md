# Channel pilot packages (VS-12-004)

A pilot package is one original short made from a channel profile config and a written episode brief, kept with
everything needed to review it and create its publication record. Code: `src/video_studio/pilot.py`.

```bash
VS_TTS_PROVIDER=kokoro VS_KOKORO_MODEL=var/models/kokoro-v1.0.onnx VS_KOKORO_VOICES=var/models/voices-v1.0.bin \
  video-studio pilot \
    --channel-config docs/pilots/operator-daily/operator-daily.json \
    --brief docs/pilots/operator-daily/ep001-invoice-renamer.json \
    --out var/pilots/operator-daily-ep001
```

Exit code 0 means every check passed; 1 means a check failed (see `verification.json`). Re-running the same
command resumes the job directory and renders nothing twice.

## Inputs

- **Channel config**: the same JSON as `video-studio channels create --config` (docs/CHANNELS.md). The pilot uses
  its template, voice, speed, caption style, `duration_s` (capped at 180 s, the Shorts limit), series, calls to
  action and disclosures. Only `format: "short"` is supported.
- **Brief** (`PilotBrief`): `series` (a key of the channel's series), `title`, `script` (docs/CUSTOM_SCRIPTS.md
  markup), `sources` (`url`, `publisher`, `claim`, optional `retrieved_at`) or a `no_sources_reason`, and
  `call_to_action` (index into the channel's list, or null). Unknown keys are refused. The chosen call to action
  is added as the closing scene unless the script already says it.

No paid call is made: the script is the brief's own text, research is off, metadata uses the deterministic
fallback (`VS_METADATA_LLM` is forced off), and media comes from `VS_MEDIA_PROVIDER` (procedural by default).

## Output (in `--out`)

| File | What |
|---|---|
| `output.mp4`, `captions.srt`, `script.json`, `timeline.json`, `media.json`, `narration.json` | the normal pipeline job |
| `metadata.json`, `cover.jpg` | title, description (+ the channel's `description_notice`), hashtags, `contains_synthetic_media`, `made_for_kids` |
| `verification.json` | independent checks and the samples below |
| `verification/frame_{0,1,2}.png`, `verification/audio_sample.wav` | frames at 10/50/90 % and 5 s of audio, for a person to inspect |
| `package.json` | channel config used, brief, narrated script, sha256 of every artifact, provenance, costs, degraded parts, review reasons |

## Checks (`verify_package`)

| Check | Passes when |
|---|---|
| checksum | sha256 of `output.mp4` equals the one the pipeline recorded |
| decode | a full `ffmpeg -f null` decode prints no errors |
| resolution | the timeline's size (1080x1920) |
| duration | 10 s to the channel's `duration_s` (max 180 s) |
| audio | an audio stream with mean level >= -40 dB |
| caption_timing | cues are in order, non-empty and end inside the video |
| caption_text | >= 90 % of the narrated words appear in the captions |
| frames | each sampled frame has luminance standard deviation >= 4 (not blank) |

## Review

`package.json` always has `review.required: true` and `publish_ready: false`. `degraded` lists fallbacks
explicitly: procedural visuals instead of footage or demos, espeak instead of Kokoro, fallback metadata, and a
script cut to fit the length. The checks do not judge whether the visuals fit the words; a person does, from the
sampled frames.

## Register for publication (`pilot-register`)

```bash
video-studio pilot-register --tenant <tenant-id> --channel operator-daily --package pilot1 \
  [--publish-at 2026-11-02T14:00:00+00:00]
```

Server-side (uses `VS_DATABASE_URL` and `VS_DATA_DIR`). It turns a verified package into a succeeded job and a
publication in `awaiting_review`, and prints both ids. It refuses when:

- `package.json` says verification failed;
- any artifact listed in `package.json` is missing or its sha256 changed since the build;
- the package's channel config is not a saved version of the tenant's profile `--channel` (the job records the
  matching version, so a later profile edit does not change it);
- the profile belongs to another tenant, or `--publish-at` has no offset or is in the past.

The package is copied (without `work/`) into the job directory; the source directory is not changed. The job is
keyed by the video's sha256, so a re-run returns the same job and publication. Nothing is approved: a person
reviews the frames, audio sample and `degraded` reasons, then approves through `POST /v1/publications/{id}/approve`
(docs/PUBLICATIONS.md). The upload itself still needs the channel's bound credential.

## Not yet

- Long-form (`format: "long"`) pilots: VS-12-008.
