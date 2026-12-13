"""The text of GET /llms.txt: what an agent needs to use this API, following the llmstxt.org layout."""

# ruff: noqa: E501

TEXT = """# Video Studio

> API that turns a topic or script into a narrated, captioned vertical video (1080x1920 MP4), and captions videos you upload.

Base URL: {base}
Auth: send `Authorization: Bearer <api-key>` on every /v1 request. An unknown key gets 401.
Requests and responses are JSON. A 429 carries Retry-After. Another tenant's resource is 404.
Every response includes an `X-Request-ID` header (send 8-64 ASCII letters, digits, or `._-` to correlate requests).

## Make a video

1. POST /v1/jobs with {{"topic": "How tides work"}}. Optional: template, voice, speed, visuals, script, transition, effects, webhook_url, webhook_events. The answer is 202 with the job `id`. Send an Idempotency-Key header to retry safely.
2. Wait: stream live SSE progress from GET /v1/jobs/{{id}}/events (supports Last-Event-ID resume, 15 s heartbeats, closes on terminal state) or `video-studio jobs events <id> [--json] [--from-event-id ID]` (exits 0 succeeded, 1 failed, 10 cancelled), pass webhook_url, or poll GET /v1/jobs/{{id}} (`?wait_s=25` long-polls up to 25 s) until status is succeeded, failed or cancelled. A render takes minutes, so poll no faster than every 10 s without wait_s. `video-studio make --wait` and `video-studio export --wait` prefer SSE and fall back to polling.
3. GET /v1/jobs/{{id}}/files returns download links for the video and its captions.
4. Dead-letter queue: jobs quarantined after repeated worker crashes appear in GET /v1/jobs/dead-letter (and GET /v1/jobs/dead-letter/{{id}}) and can be replayed with POST /v1/jobs/{{id}}/requeue or `video-studio dlq list|show|requeue <id> [--json] [--yes]`.

Options: GET /v1/templates, GET /v1/voices, GET /v1/visuals, GET /v1/transitions, GET /v1/caption-styles.
Review a script first: POST /v1/drafts, PATCH /v1/drafts/{{id}}, POST /v1/drafts/{{id}}/render.
Caption your own video: POST /v1/uploads, then POST /v1/jobs with source_upload_id.
Creative renders: POST /v1/creative/renders/estimate, POST /v1/creative/renders (requires Idempotency-Key; returns 202), and POST /v1/creative/batches.

## Edit your own media

POST /v1/studio/media (multipart) or POST /v1/studio/media/import (a public https url) makes a project. POST /v1/studio/projects/<id>/transcribe, then GET /v1/studio/projects/<id>/transcript gives numbered words.
POST /v1/studio/projects/<id>/edits with a list of ops (delete_words, keep_words, move_words, remove_fillers, remove_silences ...) edits by word number and returns a diff; POST .../edits/undo takes it back. Nothing is rendered until POST .../render (or .../clips, .../cleanup, .../revoice).
Long work is a job: GET /v1/jobs/<id> with wait_s=25 waits up to 25 s. POST .../instructions with plain words ("tighten the intro") lets the server's agent do the edit; conversational agent run events follow GET /v1/agent/conversations/{{id}}/events?after=0. POST /v1/studio/animations makes a whole animated video from a topic when the operator enabled it. Details: docs/AGENT_API.md.

## Errors

Every native 4xx/5xx response returns the uniform `ErrorResponse` JSON envelope with both legacy top-level `detail` and structured `error`: `error.code` (stable snake_case), `error.message`, `error.status`, `error.retryable` (boolean), `error.request_id` (matching the `X-Request-ID` header), and optional `error.details`.
Use `error.code` and `error.retryable` to decide whether to retry: `unauthorized` (401), `not_found` (404, including cross-tenant), `conflict` / `idempotency_conflict` (409), and `validation_error` (422, field errors in `error.details.errors`, submitted values stripped so secrets never echo) are not retryable; `rate_limited`, `concurrency_limit_reached`, and `quota_exceeded` (429), `internal_error` (500), and `service_unavailable` / `database_unavailable` / `server_busy` / `storage_unavailable` (503) are retryable — honor `Retry-After` / `error.details.retry_after_s`.
Compatibility exceptions: `/v1/descript/*` keeps its `DescriptError` body for 400/401/403/404/409/429 responses, and `GET /ready` returns its dependency status object on 503. Full catalog: docs/ERRORS.md.

## Localize, subtitles, and dubbing

GET /v1/localize/languages lists 26 supported languages (Latin, Cyrillic, Greek, CJK: zh/ja/ko, RTL: ar/he/fa/ur) with bundled OFL Noto fonts.
POST /v1/jobs/{{id}}/translations supports two_pass (faithful + expressive), summarize (auto-extracted terminology), glossary, channel_id, translation_style, and length_fit.
Manage tenant/channel terminology via GET/PUT /v1/glossaries, POST /v1/glossaries/terms, DELETE /v1/glossaries/terms/<src>.
Validate, optimize, and export subtitles (SRT/VTT/ASS) via POST /v1/subtitles/validate, POST /v1/jobs/{{id}}/subtitles/validate, GET /v1/jobs/{{id}}/subtitles?format=srt|vtt|ass, and POST /v1/jobs/{{id}}/subtitles/optimize.
Dub a finished job via POST /v1/jobs/{{id}}/dub (per-segment TTS, duration fitting, Demucs stem split or ducking, optional voice_match requiring consent_attestation; outputs dubbed MP4 + dub_track.wav).
CLI: `video-studio translate|subtitles|dub ... --json`.

## Webhooks

POST /v1/webhooks/secret once and store the secret; it is shown one time. A job with webhook_url gets one signed POST when it finishes.
Opt into signed job.stage webhooks per API key or tenant via PUT /v1/webhooks/config (GET /v1/webhooks/config reads current flags) or per job via webhook_events.
X-VS-Signature is `t=<unix seconds>,v1=<hex>`: HMAC-SHA256 with the secret over `<t>.<raw body>`. Deliveries can repeat: dedupe on X-VS-Delivery.
Delivery state: GET /v1/jobs/{{id}}/webhook.

## Media tools

GET /v1/tools lists single-purpose media tools (video-trim, clip-merge, speed-ramp, frame-extract, extract-audio, audio-separate, color-correct, video-diff) and their parameter JSON Schemas. GET /v1/tools/<name> inspects one tool. POST /v1/tools/<name>/runs queues an async worker job (202) and persists outputs as tenant assets downloadable via GET /v1/jobs/<id>/files. CLI: `video-studio tools list|show|run [--local] [--json]`. Note: `src/video_studio/tools/` (media-processing tools) is distinct from `src/video_studio/agent/tools.py` (the conversational LLM agent's tool catalog). Details: docs/TOOLS.md.

## 3D modeling & camera shots (Sculta)

GET /v1/model3d/status checks Sculta (external GPL-3.0 binary, used instead of Blender) and headless-Chromium availability.
POST /v1/model3d/eval evaluates Sculta-Pipe source into GLB/PNG/SVG artifacts plus inspect/lint JSON.
POST /v1/model3d/shot renders a GLB mesh with Three.js camera moves (turntable, dolly, orbit, reveal) and lighting presets (studio, dramatic, warm, cool, flat) into a deterministic MP4.
CLI: `video-studio model3d status | eval <file.pipe> --out x.glb --render x.png --draw x.svg | shot <glb> --move turntable --seconds 6 -o shot.mp4` (all support `--json`). Details: docs/3D.md.

## CLI

Install the `video-studio` CLI and configure it non-interactively with `VS_API_URL` and `VS_API_KEY` (or `video-studio login`), plus `--no-color` / `NO_COLOR=1`.
Pass `--yes` to skip confirmation prompts on destructive or state-changing commands (`purge`, `keys revoke`, `keys rotate`, `assets delete`, `drafts delete`, `uploads delete`, `channels credential remove`, `webhooks rotate`, `publications approve`), and `--json` for raw JSON output where supported (`jobs events`, `account`, `assets list`, `clips`, `webhooks status`, `production costs`, `creative compositions/still/render`).
Core commands: `video-studio make "<topic>"`, `video-studio watch <id>`, `video-studio jobs events <id>`, `video-studio show <id>`, `video-studio jobs`, `video-studio batch <file>`, `video-studio export <id> --preset vertical|square|landscape`, `video-studio ask "<text>"`, and `video-studio creative ...`. See docs/CLI.md.

## MCP

The MCP server (`video-studio-mcp`, stdio by default or `--http --port 8765` for Streamable HTTP) exposes tools covering videos (create_job, job_status, job_files, list_templates, list_voices, write_script, create_batch, create_experiment), drafts (create_draft, update_draft, render_draft), uploads (upload_file, list_uploads, create_caption_job), presets, clips (suggest_clips, make_clips), studio editing (upload_media, transcribe, edit_transcript, render, compose_project_sources, start_editing_workflow, wait_for_job), creative elements/renders/batches, conversational agent runs/schedules/memory, channels/publications, film director tools (create_style_bible, use_style_bible, list_film_styles, run_film_style_test, generate_film_ideas, plan_film, approve_film, revise_film, render_film, fix_film, export_film, generate_film_thumbnails, generate_film_titles, preview_shot_frame, approve_shot_frame, render_shot_from_gate), media tools (tools_list, tools_run), 3D modeling (model3d_status, model3d_eval, model3d_shot), and localization/subtitles/glossaries/dubbing (list_localize_languages, translate_job_localized, dub_job, validate_subtitles, export_subtitles, optimize_subtitles, get_glossary, upsert_glossary_terms, delete_glossary_term). Tool errors return structured JSON with `code` and `retryable`.
Install the `mcp` extra of the video-studio package, set VS_API_URL and VS_API_KEY, and run `video-studio-mcp`. See docs/MCP.md for the full REST-to-MCP coverage table.

## Style bibles and no-voiceover animated films

Manage versioned channel rules: POST/GET/PATCH/DELETE /v1/style-bibles, POST /v1/style-bibles/{{id}}/use (CLI: `video-studio style-bible create|list|show|edit|use`).
List 23 built-in animation styles: GET /v1/films/styles; render side-by-side comparisons: POST /v1/films/style-test (CLI: `video-studio film styles`, `video-studio film style-test`).
Approval-gated film workflow: POST /v1/films/ideas (with optional reference screenshot), POST /v1/films/plan (starts `awaiting_approval`), POST /v1/films/{{id}}/approve or /revise, POST /v1/films/{{id}}/render (enforces reference-frame gate unless `skip_frame_gate: true`), POST /v1/films/{{id}}/fix, POST /v1/films/{{id}}/export, POST /v1/films/{{id}}/thumbnails (3 at 1280x720, <= 3 words), POST /v1/films/{{id}}/titles (5). Shot frame gates: POST /v1/films/shots/preview, POST /v1/films/shots/<gate_id>/approve|reject|render. CLI: `video-studio film ideas|plan|approve|revise|render|fix|export|thumbnails|titles|shot`. Details: docs/FILM_WORKFLOW.md.

## Docs

Full route reference: docs/API.md. Error catalog: docs/ERRORS.md. Agent editing API: docs/AGENT_API.md. CLI reference: docs/CLI.md. MCP coverage: docs/MCP.md. Ask the operator for a copy.
"""


def render(base_url: str) -> str:
    return TEXT.format(base=base_url.rstrip("/"))
