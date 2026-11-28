# Agent video-editing API

An API and an MCP server that let an agent edit video and audio by editing the words, and make whole animated videos
from a topic. It extends what was already here: the same API keys, tenants, quotas, jobs, webhooks and signed downloads,
and the same editing agent (`/v1/agent/...`, [AGENT.md](AGENT.md)). It adds no second agent, session store,
cost tracker or permission model.

Route reference: [API.md](API.md#studio-edit-media-by-editing-its-words). What the agent may call, and why not the rest:
[agent/EDIT-SURFACE.md](agent/EDIT-SURFACE.md).

## What it does

| Capability | How | Status |
|---|---|---|
| Upload media | `POST /v1/studio/media` (multipart, up to 512 MB) or `POST /v1/uploads` (resumable, chunked) | done |
| Import from a link | `POST /v1/studio/media/import`: a job; https only, public addresses only, redirects re-checked | done |
| Projects, folders, search | `GET/POST /v1/studio/projects`, `GET /v1/studio/folders`; `q` searches names and transcripts | done |
| Transcription with word times | `POST .../transcribe`: local faster-whisper, free; model size per request | done |
| Transcript export | `GET .../transcript?format=json\|txt\|srt\|vtt&edited=` | done |
| Text-based editing | `POST .../edits`: delete, keep and move words or ranges; fillers; long pauses; each edit has a diff and can be undone | done |
| Captions from the edited words | `render` with `caption_style`; the burned-in captions come from the edited transcript | done |
| Plain-words editing | `POST .../instructions` runs one turn of the existing agent with the edit tools; answers with the edits and their diff | done (needs the agent on) |
| Six-stage recorded editing | `.../editing-workflow` tracks cut, beat plan, look, motion, media/sound and QA with artifact-specific reviews | supported for Studio cuts and caption motion; see limits below |
| Short clips from long media | `POST .../clips`: the clip finder picks 9:16 highlights from the current cut, each rendered with captions | done |
| Timeline export | `GET .../timeline?format=otio\|fcpxml\|edl`; a render also writes all three | done, not opened in a real editor |
| Render and signed links | `POST .../render`, then `GET /v1/jobs/{id}/files` | done |
| Jobs: list, get, wait, cancel | `GET /v1/jobs`, `GET /v1/jobs/{id}?wait_s=25`, `POST /v1/jobs/{id}/cancel` | done |
| Whole animated video from a topic | `POST /v1/studio/animations`, behind `VS_STUDIO_ANIMATION` (off by default) | done with the `fake` backend; real generator unverified |
| Voice clean-up | `POST .../cleanup`: high-pass, denoise, speech EQ, two-pass loudness; a new project | done |
| Phrase re-voice | `POST .../revoice`: the new text spoken by a TTS voice and spliced in with a crossfade | partial (see below) |
| Usage metering | `GET /v1/studio/usage`; one row per charge: minutes, renders, images, animated minutes, TTS characters | done (recorded; no invoicing) |
| Rate limits | per API key: reads, writes, uploads, and a separate small bucket for calls that queue studio work | done |
| MCP server | `video-studio-mcp`: 31 tools over the same API | done |

## Auth, tenants, limits

Send `Authorization: Bearer <api-key>` on every request. Another tenant's project, job or file is `404`. Rate limits
are per key: `read` 240 burst (4/s), `write` 30 (0.5/s), `upload` 300 (10/s), and `studio` 10 (one every 5 s) for the
calls that queue work (`transcribe`, `render`, `clips`, `cleanup`, `revoice`, `animate`, `instructions`, `import`). A `429`
carries `Retry-After`. Studio jobs count against the plan's concurrent jobs and monthly render seconds like any video; a
transcription is metered in `media_minutes` but does not spend render seconds.

## The job model

Anything slow is a job, the same table and states as a video (`queued`, `running`, `succeeded`, `failed`, `cancelled`).
The job has `kind` (`video`, `studio_transcribe`, `studio_render`, `studio_clips`, `studio_cleanup`, `studio_revoice`,
`studio_animate`, `studio_import`), `progress` (0 to 1), `stage`, `detail`, and on success `result`.

```bash
curl -s -X POST $URL/v1/studio/projects/$P/render -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: render-1' -d '{"caption_style":"pop"}'                    # 202, the job
curl -s "$URL/v1/jobs/$JOB?wait_s=25" -H "Authorization: Bearer $KEY"               # holds up to 25 s
curl -s $URL/v1/jobs/$JOB/files -H "Authorization: Bearer $KEY"                      # signed links
curl -s -X POST $URL/v1/jobs/$JOB/cancel -H "Authorization: Bearer $KEY"
```

`wait_s` is at most 30. The server lets 16 requests wait at once; past that a request gets the job's state at once, so
a client asks again. An `Idempotency-Key` makes a retry the same job (a different body with the same key is `409`).

## Editing by words

```bash
curl -s -X POST $URL/v1/studio/media -H "Authorization: Bearer $KEY" -F file=@interview.mp4 -F name=Interview -F folder=/calls
curl -s -X POST $URL/v1/studio/projects/$P/transcribe -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"model":"base"}'
curl -s "$URL/v1/studio/projects/$P/transcript" -H "Authorization: Bearer $KEY"      # numbered words with times
curl -s -X POST $URL/v1/studio/projects/$P/edits -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "label": "tighten",
  "ops": [{"op":"remove_fillers"}, {"op":"remove_silences","min_silence_ms":700,"keep_ms":250},
          {"op":"delete_words","from_word":120,"to_word":168}]}'
```

Operations name words by their number in the **source** transcript. The numbers are fixed when the media is transcribed,
so several operations in one request, or edits made one after another, never shift each other. A cut lands in the
middle of the silence on each side of the words, never inside a sound. The answer's `edit.diff` is computed from the
cut before and after, not from the operations:

```json
{"duration_ms_before": 61400, "duration_ms_after": 52800, "changed_ms": -8600,
 "removed": [{"from_word": 120, "to_word": 168, "start_ms": 40100, "end_ms": 44900, "text": "so um anyway as I was saying ..."}],
 "restored": [], "order_changed": false, "segments_before": 1, "segments_after": 14}
```

`edits/undo` puts back the cut an edit replaced. Re-transcribing a project clears its cut, because word numbers change.
A reorder (`move_words`) is rendered segment by segment so memory stays flat on long media.

## Six-stage recorded editing

Create a workflow for a Studio project with `PUT .../editing-workflow`, then use the existing agent or API to submit
each stage in order. Stage submission queues a `studio_editing_stage` job; use the existing job status and retry
mechanisms. The agent can call `start_editing_workflow`, `get_editing_workflow`, `record_editing_stage`, and
`request_editing_review`. The last tool always asks the user about the exact artifact; it cannot approve one by itself.
The tools catalog exposes `always_ask` for actions that require a fresh answer and cannot use a standing grant.
Look, motion and QA pause for review. A changed brief, transcript, cut or earlier artifact makes dependent stages stale.

The cut uses a real Studio render. A beat plan records source word IDs, playback times and a reason for any text;
displayed digits must occur in its selected words. The look keeps the director's `StyleBible`, a supported caption
style, optional color, size and position settings, and three server-generated samples on frames of the actual cut.
The approved caption profile is frozen with the look. Render the motion sample with `editing_look_sha256` set to that
look's artifact hash; the same profile is applied by the renderer. The media/sound render uses that look too.
Media/sound records the final render and normalization setting. To use `clean_audio`, wait for its
job, render the returned child project, then pass both `cleanup_job_id` and the child render job ID to media/sound.
Set `editing_workflow_project_id` to the original project when rendering the child. The workflow checks the cleaned
source hash and invalidates later stages if that child changes. QA measures the current output and
supplies fresh frames. Render, approval and publication authority remain separate.

`list_audio_effects` lists music and sound effects in the configured local effects pack. An optional `soundtrack` on
`render_project` selects a music ID, gain and ducking plus up to eight sound cues with times and gains. The worker
checks each file against its manifest, mixes it into the render and records its hash and license. Missing or changed
files fail the job. Audio listening remains a separate check.

`list_broll_assets` lists clips uploaded to the account. `render_project` can place them with output times and a layout;
the existing B-roll compositor places them beneath captions and keeps the original audio. In a workflow, each placement
must fit a beat with a graphic reason. Results retain the asset hashes and user-supplied license and author. The desktop
timeline exports do not yet contain these cutaways.
New uploads bind their sidecar to the clip name and hash; older unbound license and author fields remain unverified.

Current scope is caption-style motion and registered B-roll on an existing Studio render. The structured caption profile is applied; the
broader style description is a plan, not a general-purpose graphics system. Reference uploads are checked for tenant ownership, not visually interpreted by this
stage. Generated graphics, visual/audio listening, perceptual lip sync and full
decode are not established by recording the stages. The `unverified` field lists these limits. Use existing Studio
tools for edits and jobs; this workflow does not add a new model provider or authorize paid media.

In plain words: `POST /v1/studio/projects/$P/instructions` with `{"instruction": "tighten the intro"}` starts a conversation of
the existing agent, which reads the transcript and edits with `edit_transcript`. The answer lists its edits and their
combined diff, and they are undoable like any other. It needs `VS_AGENT_ENABLED` and spends from the agent budget.

## Animated videos

`POST /v1/studio/animations {"topic": "Why we dream"}` makes a script, voice, pictures and animation and returns a project
that is already transcribed, so it can be edited, clipped and re-voiced like recorded media. The generator is
[AnimationUnlimited](https://github.com/connorodea/AnimationUnlimited), a private repo that is **not merged into this
repository yet**. It is an optional dependency (`pip install 'video-studio[animation]'`, needs git access to that repo)
used only through an adapter (`src/video_studio/studio/animation.py`): when the repositories merge, one function
(`_load_animationunlimited`) changes. It runs as a subprocess with an allow-listed environment.

`VS_STUDIO_ANIMATION` is `off` (default; the endpoint answers `503`), `fake` (a small real mp4 made with ffmpeg, for
tests and demos) or `animationunlimited`. The real generator calls paid providers with the **operator's** keys (a
language model, an image model, a voice), so it is never on by default. Today it renders 1920x1080 only; a 9:16 request
is refused. `GET /v1/studio/capabilities` says what is ready.

## MCP server

`video-studio-mcp` runs on your machine and calls the API with your key. Install and add it to Claude Code:

```bash
uv tool install 'video-studio[mcp] @ <path to this repository>'
claude mcp add video-studio --env VS_API_URL=https://<your server> --env VS_API_KEY=<api-key> -- video-studio-mcp
claude mcp list        # video-studio should show as connected
```

For Codex or any client that takes a config file: `{"mcpServers": {"video-studio": {"command": "video-studio-mcp",
"env": {"VS_API_URL": "...", "VS_API_KEY": "..."}}}}`. Without the two variables it uses the login saved by
`video-studio login`.

| Group | Tools |
|---|---|
| Media | `upload_media` (a local file), `import_media_from_url`, `create_project` |
| Projects | `list_projects`, `list_folders`, `get_project`, `update_project`, `delete_project` |
| Words | `transcribe`, `get_transcript`, `edit_transcript`, `list_edits`, `undo_edit`, `edit_with_instruction` |
| Output | `render`, `make_clips`, `clean_audio`, `revoice_phrase`, `export_timeline`, `make_animated_video` |
| Jobs | `list_jobs`, `wait_for_job`, `cancel_job`, `download_job_files` |
| Account | `get_studio_usage`, `get_studio_capabilities` |
| Videos from a topic | `create_job`, `job_status`, `job_files`, `list_templates`, `list_voices` |

A typical session: `upload_media` -> `transcribe` -> `wait_for_job` -> `get_transcript` -> `edit_transcript` ->
`render` -> `wait_for_job` -> `download_job_files`. Tool errors carry the API's status and reason.

## Metering

Each successful job writes one row per charge to `studio_usage`: `media_minutes` (minutes of audio or video read or made),
`renders` (files rendered), `images`, `animated_minutes`, `tts_chars`. A job that ran twice writes its rows once.
`GET /v1/studio/usage?days=30` sums them by kind and by day. Nothing is billed from them yet.

## What this is not: compared with a full desktop editor

It covers the editing that can be said in words and checked by numbers. It is not a replacement for a desktop editor,
and these are the honest limits:

- **Picture editing.** There is no cutting by what is on screen, no multi-track timeline, no layers, no keyframes, no
  colour work, no transitions or effects you place by hand, no stock library, no screen-recording tools. Cuts follow the
  words; the picture follows the cuts. Use `edit.otio`, `edit.fcpxml` or `edit.edl` to continue in an editor.
- **Timeline files are unproven in real editors.** FCPXML and OTIO were checked by parsing and by frame arithmetic, not
  opened in Resolve, Premiere or Final Cut. The EDL is non-drop-frame even at 29.97 fps, so timecode drifts about 0.1%.
- **Re-voice is partial.** The new phrase is spoken by a TTS voice, not by the original speaker: for a recording of a
  person it needs a `voice` (a Voicebox profile of theirs, if connected). The picture of that stretch is held or cut
  short to match, so lips will not match: good for narration, animated and b-roll video, poor for a talking head.
- **Clean-up is one fixed chain** (80 Hz high-pass, FFT denoise, presence lift, 250 Hz cut, loudness). It is measured on
  synthetic tones, not tuned on voices, and has no "studio sound" model, de-reverb or de-click.
- **No speaker labels, no overdub of a person's voice, no eye contact, no green screen, no translation of audio.**
  Transcripts are one speaker's stream; accuracy is Whisper's (the `base` default is fast and fair, `small` and `medium`
  are better and slower).
- **Fillers are the ones Whisper writes out.** It is prompted to keep "um" and "uh", but it still drops some; a word like
  "like" is removed only when you name it (`remove_fillers` with `words`).
- **Plain-words editing is as good as the model and the transcript.** It edits with the same operations you can call, so
  its work is reviewable and undoable, but it does not see the picture.
- **Animated videos** depend on a private generator that is not part of this repository yet, always cost the operator
  provider fees, are 16:9 only, and have not been run end to end here against the real providers.
- **Scale.** Multipart upload is for files up to 512 MB (resumable upload for more). Transcription runs at about real
  time on CPU. A cut with thousands of segments renders in one filter graph; the first runs on hours-long media have not
  been measured.

## Running it

Needs ffmpeg, and `uv sync --extra asr --extra mcp` for speech recognition and the MCP server. Settings (all `VS_` environment
variables): `STUDIO_WHISPER_MODEL` (default: `UPLOAD_WHISPER_MODEL`), `STUDIO_MAX_CLIPS`, `STUDIO_ANIMATION`,
`STUDIO_ANIMATION_RENDER_BACKEND`, `STUDIO_ANIMATION_TIMEOUT_S`. Migration `0026` adds `jobs.kind` (default `video`, so
existing rows and the live app are untouched) and three tables. Tests: `tests/test_studio_*.py`, `tests/test_mcp_server.py`;
`tests/test_studio_whisper.py` runs the real `tiny.en` model when it is cached (or `VS_TEST_REAL_WHISPER=1`).
