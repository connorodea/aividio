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
| Jobs: list, get, wait, stream, cancel | `GET /v1/jobs`, `GET /v1/jobs/{id}?wait_s=25`, `GET /v1/jobs/{id}/events` (SSE), `POST /v1/jobs/{id}/cancel` | done |
| Whole animated video from a topic | `POST /v1/studio/animations`, behind `VS_STUDIO_ANIMATION` (off by default) | done with the `fake` backend; real generator unverified |
| Voice clean-up | `POST .../cleanup`: high-pass, denoise, speech EQ, two-pass loudness; a new project | done |
| Phrase re-voice | `POST .../revoice`: the new text spoken by a TTS voice and spliced in with a crossfade | partial (see below) |
| Usage metering | `GET /v1/studio/usage`; one row per charge: minutes, renders, images, animated minutes, TTS characters | done (recorded; no invoicing) |
| Rate limits | per API key: reads, writes, uploads, and a separate small bucket for calls that queue studio work | done |
| MCP server | `video-studio-mcp`: local tools over the same API | done |

## Descript-compatible clients

Set the API base URL to `/v1/descript` and send the same Studio bearer key. Native Studio and MCP clients continue to use their existing routes. This adapter reads the current Studio projects and edits.

| Method and path under the base URL | Supported behavior |
|---|---|
| `GET /status` | Returns the authenticated workspace's UUID, name and adapter contract version. |
| `GET /projects` | Lists this workspace's current projects, with name, direct folder and timestamp filters, sort direction and opaque keyset cursors. Supply the same filters and sort order on the next request. |
| `GET /projects/{project_id}` | Returns the source inventory, default cut and saved named compositions. A single-source Studio project exposes its project UUID as its composition UUID. |
| `GET /search` | Finds projects by name or edited transcript, media by filename, and project or media library folders by name. A project folder opens its child folders and projects. A media library folder also supplies the `folder_id` for a later drive import. |
| `POST /jobs/import/project_media` | Creates a private project from one audio or video file, builds a composition from HTTPS videos with an optional single signed upload, or adds HTTPS originals to an existing project. Poll the returned job ID. |
| `POST /jobs/import/drive_media` | Imports 1–100 named files to a workspace folder from HTTPS sources or signed uploads. Send `X-Studio-Media-Rights` for the batch. |
| `GET /jobs` | Lists this workspace's recent media imports and editing jobs. Filters include type, project and UTC creation bounds. The default lookback is seven days and the maximum is 30. Each cursor preserves the first page's time window. |
| `GET /jobs/{job_id}` | Returns the job state, project UUID and a link that opens the project in Studio. Completed editing jobs include the agent response and whether the timeline changed. Completed imports include the file name and verified media duration when available. |
| `DELETE /jobs/{job_id}` | Cancels a queued import or editing job, or requests cancellation at the running worker's next checkpoint. A repeated cancellation returns 204. A completed or failed job returns 409. |
| `GET /agent/models` | Lists available Studio editing models and aliases with relative cost tiers for the authenticated workspace. An unavailable agent returns an empty catalog. |
| `POST /jobs/agent` | Edits an existing project or creates a short, silent portrait title card in a new private project. Returns a job ID, conversation ID, project link and resolved model. |
| `POST /edit_in_descript/schema` | An approved partner issues a single-use link for one WAV, MP3, FLAC, M4A, MP4 or MOV source. The recipient signs in, selects a folder and confirms the import. A native FLAC must contain one FLAC audio track and may carry embedded cover art. An M4A must contain one AAC audio track. Studio checks the container and track before attaching the original to the recipient's project. |
| `POST /export/transcript` | Downloads the edited composition in TXT, Markdown, HTML, RTF, DOCX or SRT. The attachment includes `X-Composition-Id`. |

Search accepts inclusive UTC dates or timestamps, repeated `type` and `match` filters, and relevance, newest or oldest ordering. The default limit is 30 and the maximum is 100. The owner filter and layout pack type return 400. A content-only query yields matching project transcripts. Visual-only search returns 403. Results include only records visible to the caller.

For a URL import, send `{"project_name":"Field study","add_media":{"field.mp4":{"url":"https://media.example.com/field.mp4","language":"en"}}}`. Omit `language` for automatic detection with the cached multilingual model. Project imports accept an optional folder path and the Studio `Idempotency-Key` header. The worker requires locally installed weights and a tokenizer. For a direct upload, replace the URL item with `{"content_type":"video/mp4","file_size":123456,"language":"en"}`, using the exact file size in bytes. Read `upload_urls["field.mp4"].upload_url` from the 201 response. Send the unmodified bytes to that URL with HTTP PUT and `Content-Type: application/octet-stream`. The signed URL supplies upload authorization and expires after three hours. Verification succeeds with HTTP 204 and queues transcription. A repeated PUT with identical bytes is accepted during the upload window. The server applies the plan quota and a 512 MiB limit per file.

Add HTTPS originals to a project with a ready uploaded master by passing its `project_id`. This adds source files without changing the current edit or transcript.

```json
{
  "project_id": "12345678-1234-1234-1234-123456789abc",
  "add_media": {
    "Field-audio.wav": {"url": "https://media.example.com/field-audio.wav"},
    "Camera-B.mp4": {"url": "https://media.example.com/camera-b.mp4"}
  }
}
```

To save independent cuts over retained videos, send the existing project UUID and one to sixteen named compositions. Omit `add_media`. For example:

```json
{"project_id":"12345678-1234-1234-1234-123456789abc","add_compositions":[{"name":"Intro","clips":[{"media":"intro.mp4"}]},{"name":"Recap","clips":[{"media":"recap.mp4"},{"media":"intro.mp4"}]}]}
```

The job result lists each created composition UUID. Project detail lists the default cut and the named cuts. Pass a named UUID to `POST /v1/descript/export/transcript` for that cut's transcript snapshot. The default cut keeps its project UUID. Each project supports up to 100 saved named cuts. An audible cut requires retained word timings for every clip. A muted cut exports an empty transcript. Deleting an uploaded file removes its media bytes. Deleting the project also removes its saved cuts and their transcript snapshots. To export a private MP4, submit the named UUID to `POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render`. Fetch the signed `output.mp4` from the completed job. The saved cut supports up to 64 ordered clips from retained, ready local uploads within the staging-byte and duration limits. Media publishing and agent editing use the default cut.

To make a new project with one composition, pass `add_compositions` with one entry. List the source names in playback order under `clips`. If any clip sets `mute: true`, the whole composition is silent. The composition uses a 30 fps canvas, and the worker retains all originals, including any omitted from `clips`.

```json
{
  "project_name": "Field study",
  "add_media": {
    "Intro.mp4": {"url": "https://media.example.com/intro.mp4"},
    "Field.mp4": {"url": "https://media.example.com/field.mp4"}
  },
  "add_compositions": [{
    "name": "First cut",
    "width": 1080,
    "height": 1920,
    "clips": [{"media": "Intro.mp4"}, {"media": "Field.mp4"}]
  }]
}
```

Both batch modes require local media storage. A new composition accepts public HTTPS originals and can include one signed PUT source alongside them. The response includes one job and an upload URL for that file. An existing-project batch requires HTTPS originals. A batch may name up to 100 originals and use up to 150 MiB in total. Existing-project imports allow up to four minutes of combined source duration. A composition can play up to 64 clips and four minutes of video. Existing-project imports add files to the source list. Multitrack sequences and new compositions in existing projects are unavailable.

For a partner handoff, configure `VS_DESCRIPT_PARTNER_HOSTS` with the issuing tenant UUID and its approved HTTPS hostnames. Send `{"partner_drive_id":"<issuer UUID>","project_schema":{"schema_version":"1.0.0","files":[{"uri":"https://media.example.com/field.mp4","name":"field.mp4"}]}}`. The response contains a link that expires in three hours. The file can start at zero. The initial request creates the link and redemption creates the project in the recipient's workspace. The same host rules apply to redirects.

Model catalog entries come from the configured Studio provider and its budget. The default priced Haiku route has a low tier. Use `VS_AGENT_MODEL_COST_TIER` for a custom model. The native project instruction route remains available for editing. To edit a private project, send `{"project_id":"<project UUID>","prompt":"Remove the first three words."}` to `POST /jobs/agent`. A caller can also specify its composition and an available model ID. Reuse the same `Idempotency-Key` when retrying. Poll the job ID for the result. To continue the same edit, send its returned conversation ID with the same project and the next prompt. The worker sees the earlier turns. An omitted model retains the previous model and reports `inherited`. A previous turn must finish before another can start.

To create a card, send `{"project_name":"Pocket File Lab opening","prompt":"I need a 4 second opening card reading “Pocket File Lab”."}` to `POST /jobs/agent`. Supply a duration of 1–10 seconds and one quoted line or topic. The local-storage worker creates a silent, editable 720×1280 video. Poll the job before using the project ID to edit or publish it. A request for a soundtrack, narration or several scenes exceeds this creation mode.

Use `POST /v1/descript/jobs/publish` with a `project_id` and optional `composition_id`, `media_type`, `resolution` and `access_level`. The workspace default is private. Use `unlisted` to allow anyone with the link to view the cut and captions, with search indexing disabled. Use `public` to allow viewing and indexing. Studio does not submit these links to search engines or external platforms. Drive membership sharing receives an explicit error.

Add an optional `callback_url` to a project import, drive import, agent edit or publish request. Studio sends the final job status to this public HTTPS address, including completion, failure and cancellation. The body follows `GET /v1/descript/jobs/{job_id}`. Studio encrypts the full address and signs each delivery. Use `POST /v1/webhooks/secret` before submitting jobs to obtain a verification key. Deduplicate retries on `X-VS-Delivery`. Reusing an idempotency key requires the same callback address.

A native Studio render or a Descript publication exports the complete edited timeline. An over-limit cut receives HTTP 422 before queueing. Self-hosted operators can set `VS_STUDIO_FULL_LENGTH_EDIT_TENANTS` to a JSON array of workspace UUIDs on both the API and worker. Those workspaces can export existing cuts up to their source-duration allowance. Changing that setting while work is queued can cause the worker to refuse an over-limit export. Generated video and captioning jobs continue to use their plan’s video limit.

Use the returned job ID with `GET /v1/descript/jobs/{job_id}`. The worker renders the cut and transcript captured at admission. Audio uses AAC in M4A. Video uses H.264 in MP4. An audio-only source selects Audio when media type is omitted. With no resolution, video keeps its source dimensions up to a 1920-pixel long side. Explicit 480p, 720p and 1080p use that same long-side limit. Explicit 1440p and 4K use a 1440- or 2160-pixel short side and preserve the display aspect within a 3840-pixel long side. This includes portrait and rotated anamorphic video. An upload whose actual display aspect exceeds those bounds fails before encoding. Studio applies its normal plan and worker time limits.

A successful job returns a stable browser URL and a signed download URL. The same project, primary composition and media type keep the same browser URL across updates. Audio and video have separate URLs. The authenticated `GET /v1/descript/published_projects/{publishedProjectSlug}` returns the active title, duration, privacy, edited WebVTT and signed media URL. A private media URL also requires the owner's workspace bearer. Anyone with a shared media URL can read the active public or unlisted version until expiry, replacement or withdrawal. Media and caption requests recheck visibility. All download tickets expire within 15 minutes. Previously issued private tickets retain access to their pinned revision until their original deadline for the owner.

To withdraw link access, publish again with `access_level: "private"`. The change takes effect on successful completion. To withdraw immediately, send the currently published render job ID as `render_job_id` to `POST /v1/studio/projects/{project_id}/private-publications`. This also prevents a previously queued shared render from reopening the page. A fresh explicit public or unlisted request can open the same browser URL again. Previously issued anonymous media tickets stay invalid. Deleting the source project withdraws access. Already downloaded copies remain with their recipients.


A new Studio media import reserves its project before the worker starts. Its link works while queued, during processing and after cancellation or failure. A historical import appears in the compatibility job list if it references a project the caller can still open. The native jobs API retains the complete native history.

Set `VS_STUDIO_WEB_ORIGIN` to the browser-facing origin when the web app and API use different hosts. Loopback development defaults to `http://localhost:3100`. A signed-in owner can follow a project link directly. A signed-out owner returns to the linked project after signing in. The link can also select a source file or composition.

For example, send `{"project_id":"<Studio project UUID>","format":"docx","timecodes":{"on_paragraphs":true}}` to the transcript export route and save the response bytes. Omit `composition_id` to use the current cut or pass the full composition UUID, its five-character prefix, the Descript project/composition URL, or the Studio project link with an optional `?composition=<id>`. Projects require a transcript before export. SRT cues use the edited timeline. Document timecodes can be added at paragraph breaks or at intervals.

Project detail lists each current audio or video share page, with its access level, stable URL, original publication time and latest update. Project records lack creator and last-viewed metadata. Creator filtering and last-viewed sorting return a validation error. Compatibility imports group voices with Studio’s offline speaker detector. Exports preserve those source labels when words are cut or reordered. Set `include_speaker_labels` to `off`, `changes` (the default), or `every_paragraph`. Documents also support `timecodes.on_speakers`. Older transcripts without speaker data export as plain speech. Native Studio projects store editorial markers separately from spoken words. Request `include_markers` for their labels or `timecodes.on_markers` for their times in a default-cut transcript export. Share-page history is empty until Studio has a compatible publishing service. The public Descript reference also describes imports, agent jobs, search, publishing and partner operations. [Official API reference](https://help.descript.com/developers)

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
curl -N "$URL/v1/jobs/$JOB/events" -H "Authorization: Bearer $KEY"                  # live SSE stream
curl -s $URL/v1/jobs/$JOB/files -H "Authorization: Bearer $KEY"                      # signed links
curl -s -X POST $URL/v1/jobs/$JOB/cancel -H "Authorization: Bearer $KEY"
```

`wait_s` is at most 30. The server lets 16 requests wait at once; past that a request gets the job's state at once, so
a client asks again. For real-time stage and progress updates without polling, open `GET /v1/jobs/{id}/events`
(`text/event-stream`): it holds no database connection while streaming, emits `: heartbeat` comments every 15 s,
supports `Last-Event-ID` resume from a bounded Redis stream, and closes automatically once the job reaches
`succeeded`, `failed`, or `cancelled`. Python clients can iterate `Client.job_events(job_id, last_event_id=...)`.
Agents using webhooks can also opt into signed `job.stage` webhooks via `PUT /v1/webhooks/config` (per key or tenant)
or `webhook_events: ["job.stage"]` on `POST /v1/jobs`. An `Idempotency-Key` makes a retry the same job (a different
body with the same key is `409`).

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
| Saved creative designs | `list_creative_elements`, `get_creative_element`, `estimate_creative_render`, `submit_creative_render`, `submit_creative_batch`, `list_creative_batches`, `get_creative_batch`, `cancel_creative_batch` |
| Declarative timeline renders | `validate_render_spec`, `estimate_render_spec`, `create_render` |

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

### Cut from verified project sources

Submit `POST /v1/studio/projects/{project_id}/compositions` with an optional
`Idempotency-Key` and an ordered graph of original video asset IDs from that project.

```json
{"name":"Interview cut","graph":{"width":1080,"height":1920,"clips":[{"asset_id":"00000000-0000-4000-8000-000000000001"},{"asset_id":"00000000-0000-4000-8000-000000000002","mute":true}]}}
```

HTTP 202 returns `job_id` and the new editable output `project_id`. Poll
`GET /v1/jobs/{job_id}` until success before transcribing or editing the cut.
The source project keeps its original master. The local store supports up to two
distinct source videos, 64 ordered full-source clips, 150 MiB of distinct source
bytes, and four minutes at 30 fps. Workspace quotas also apply.
An accepted idempotency key returns its original receipt after source deletion.
A queued or running cut reserves render time. Cancellation or terminal failure
releases the reservation and retires the unfinished output project.

## Export word captions to OpenMontage

Use the finished caption job's `transcript.json` or save the JSON response from
`GET /v1/studio/projects/{project_id}/transcript?edited=true` for the same edit
as the video. Export the words with Python 3 from the Studio checkout.

```sh
python3 scripts/export_openmontage_captions.py transcript.json > subtitle-input.json
```

In the OpenMontage Python environment, save the subtitles with its subtitle tool.

```python
import json
from pathlib import Path
from tools.subtitle.subtitle_gen import SubtitleGen

request = json.loads(Path("subtitle-input.json").read_text())
for fmt in ("srt", "vtt"):
    result = SubtitleGen().execute({**request, "format": fmt, "output_path": f"captions.{fmt}"})
    if not result.success:
        raise RuntimeError(result.error)
```

The generated SRT and VTT contain one cue per word and preserve millisecond
boundaries and pauses. For a video with burned-in captions, use the SRT file
directly in an FFmpeg subtitles filter. OpenMontage's raw segment burn adapter
can truncate fractional seconds during conversion to milliseconds.
