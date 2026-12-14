"""The text of GET /llms.txt: what an agent needs to use this API, following the llmstxt.org layout."""

# ruff: noqa: E501

from functools import lru_cache

TEXT = """# Video Studio

> API that turns a topic or script into a narrated, captioned vertical video (1080x1920 MP4), and captions videos you upload.

Base URL: {base}
Auth: send `Authorization: Bearer <api-key>` (or a `vs_session` cookie) on every /v1 request. An unknown key gets 401.
Billing: unpaid workspaces receive 402 (`payment_required`) on non-auth/billing routes; self-serve signup is POST /v1/auth/signup, login is POST /v1/auth/login, plans are GET /v1/billing/plans, checkout is POST /v1/billing/checkout, and status is GET /v1/billing/status (CLI: `video-studio signup`, `video-studio login --email`, `video-studio account`, `video-studio billing status|checkout|portal`).
Requests and responses are JSON. A 429 carries Retry-After. Another tenant's resource is 404.
Every response includes an `X-Request-ID` header (send 8-64 ASCII letters, digits, or `._-` to correlate requests).

## Make a video

1. POST /v1/jobs with {{"topic": "How tides work"}}. Optional: template, voice, speed, visuals, visual_style (alias: style), quality_tier (alias: model_tier), script, transition, effects, webhook_url, webhook_events. The answer is 202 with the job `id`. Send an Idempotency-Key header to retry safely.
2. Wait: stream live SSE progress from GET /v1/jobs/{{id}}/events (supports Last-Event-ID resume, 15 s heartbeats, closes on terminal state) or `video-studio jobs events <id> [--json] [--from-event-id ID]` (exits 0 succeeded, 1 failed, 10 cancelled), pass webhook_url, or poll GET /v1/jobs/{{id}} (`?wait_s=25` long-polls up to 25 s) until status is succeeded, failed or cancelled. A render takes minutes, so poll no faster than every 10 s without wait_s. `video-studio make --wait` and `video-studio export --wait` prefer SSE and fall back to polling.
3. GET /v1/jobs/{{id}}/files returns download links for the video, captions (`captions.srt`, `captions.vtt`), and optional export deliverables (`preview.gif`, `captions_greenscreen.mp4`). POST /v1/jobs/{{id}}/exports accepts `vertical`/`portrait`, `portrait45` (4:5), `square`, `landscape`, `resolution` (`1080p`, `1440p`/`2k` on pro+, `2160p`/`4k` on business), `fps` 30 or 60 (60 fps requires a paid plan), `include_gif`, and `include_greenscreen_captions`. GET /v1/exports/capabilities returns the tenant plan's allowed resolutions, frame rates, presets, and duration caps (free 60 s, pro 600 s, business 1800 s).
4. Dead-letter queue: jobs quarantined after repeated worker crashes appear in GET /v1/jobs/dead-letter (and GET /v1/jobs/dead-letter/{{id}}) and can be replayed with POST /v1/jobs/{{id}}/requeue or `video-studio dlq list|show|requeue <id> [--json] [--yes]`.

Options: GET /v1/templates (built-ins + tenant custom templates with preview frames), POST/GET/PATCH/DELETE /v1/templates/{{id}}, GET /v1/voices, GET /v1/visuals, GET/POST/PATCH/DELETE /v1/visual-styles (`video-studio visual-styles list|tiers|show|create|update|delete`), GET /v1/transitions, GET /v1/caption-styles.
Dry-run estimate (quota, duration, provider cost): POST /v1/jobs/estimate (or `video-studio estimate` / `video-studio make --dry-run`).
Presets & brand kits: GET/POST /v1/presets, GET/PATCH/DELETE /v1/presets/{{id}}, POST /v1/jobs/{{id}}/preset (`video-studio presets list|create|show|update|delete|save-from-job`; reuse via `preset_id` on `POST /v1/jobs` and `POST /v1/batches`); full tenant brand kits with RGBA logo watermark, caption colors/font, and intro/outro clips: POST/GET /v1/brand-kits, GET /v1/brand-kits/default, GET/PATCH/DELETE /v1/brand-kits/{{id}}, PUT /v1/brand-kits/{{id}}/logo, PUT /v1/brand-kits/{{id}}/font, PUT /v1/brand-kits/{{id}}/intro, PUT /v1/brand-kits/{{id}}/outro (`video-studio brand-kits list|default|show|create|update|set-logo|set-font|set-intro|set-outro|delete`; pass `brand_kit_id` or `brand_kit: "default"` in POST /v1/jobs).
Consistent characters & photo-to-effect clips: GET /v1/characters/rigs, POST/GET /v1/characters, GET/PATCH/DELETE /v1/characters/{{id}}, PUT /v1/characters/{{id}}/references, PUT /v1/characters/{{id}}/rig, POST /v1/characters/{{id}}/train, GET /v1/characters/{{id}}/pose-sheet (pass `character_id` to POST /v1/jobs to reuse one trained character across jobs; real-person photos require `consent_attestation`); photo-to-effect clips from one image or character: GET /v1/photo-effects/presets, POST /v1/photo-effects, POST /v1/photo-effects/upload, GET /v1/photo-effects, GET/DELETE /v1/photo-effects/{{id}}, GET /v1/photo-effects/{{id}}/files/<filename> (CLI: `video-studio characters rigs|list|show|create|update|add-reference|set-rig|train|pose-sheet|render-job|delete` and `video-studio photo-effects presets|create|list|show|download|delete`, all with `--json`).
Review a script first: POST /v1/scripts (`video-studio scripts create`), or POST /v1/drafts, PATCH /v1/drafts/{{id}}, POST /v1/drafts/{{id}}/render.
Multi-speaker podcasts & AI news scripts: GET /v1/dialogues/voices, POST/GET /v1/dialogues, GET/PATCH/DELETE /v1/dialogues/{{id}}, POST /v1/dialogues/{{id}}/render (`video-studio dialogues voices|create|list|show|edit|render|delete --json`). Dialogue mode assigns distinct per-speaker voices (`consent_attestation` required for `voicebox:` voices); news mode requires public HTTPS sources (`sources` or RSS/Atom `feed_urls`) and cites every source in `description.txt`, `metadata.json`, and a closing Sources card.
Edit or translate finished captions: POST /v1/jobs/{{id}}/edits (`video-studio jobs edit`), POST /v1/jobs/{{id}}/translations (`video-studio jobs translate`).
Edit scenes (reorder, replace with upload, regenerate from prompt) and view version lineage: GET/POST /v1/jobs/{{id}}/scenes, GET /v1/jobs/{{id}}/versions (`video-studio scene-editor list|reorder|replace|regenerate|edit|versions`).
Caption your own video: POST /v1/uploads, then POST /v1/jobs with source_upload_id (supports per-language configurable `filler_words`, `replace_default_fillers`, `filler_language`; writes `before_duration_ms`, `after_duration_ms`, `removed_duration_ms`, and `cut_list` in `timeline.json`).
Transcript cuts & word deletion: GET /v1/transcript-cuts/fillers, GET /v1/jobs/{{id}}/transcript, POST /v1/jobs/{{id}}/transcript/cuts/preview, POST /v1/jobs/{{id}}/transcript/cuts (produces a frame-synced child job with deleted words/fillers cut; CLI: `video-studio transcript-cuts fillers|show|preview|apply --json`).
Multimodal source inputs (article URL, PDF upload, social post text, audio upload): POST /v1/jobs with `source` (kind `url`, `pdf`, `social_post`, or `audio`; PDF uploads use POST /v1/uploads with `.pdf` files). CLI: `video-studio sources url|pdf|social|audio [--dry-run] [--wait] [--download DIR] [--json]`. MCP: `create_source_job`.
Auto B-roll on uploaded footage (0-100% frequency slider; cover, split 50/50, PiP layouts; full timeline.json provenance): GET /v1/broll/layouts, POST /v1/broll/plan, POST /v1/broll/jobs (supports Idempotency-Key), GET /v1/broll/jobs/{{id}}/manifest (CLI: `video-studio broll layouts|plan|compose|manifest --json`).
Creative renders: POST /v1/creative/renders/estimate, POST /v1/creative/renders (requires Idempotency-Key; returns 202; supports optional `chunk_frames` and `concurrency` for deterministic parallel chunk rendering), POST /v1/creative/renders/benchmark (`video-studio renders benchmark --json`), and POST /v1/creative/batches.
Suggest clips from a transcript: POST /v1/clips/suggest (`video-studio clips suggest`).
Magic Clips (long video to N vertical captioned Shorts): POST /v1/clips, GET /v1/clips (sorted by score), GET /v1/clips/{{id}} (`video-studio magic-clips create|list|show --json`).
Voicebox & billing: `video-studio voicebox show|set|delete|test`, `video-studio billing checkout|portal`, `video-studio batches show`.

## Edit your own media

POST /v1/studio/media (multipart) or POST /v1/studio/media/import (a public https url) makes a project. POST /v1/studio/projects/<id>/transcribe, then GET /v1/studio/projects/<id>/transcript gives numbered words.
POST /v1/studio/projects/<id>/edits with a list of ops (delete_words, keep_words, move_words, remove_fillers, remove_silences ...) edits by word number and returns a diff; POST .../edits/undo takes it back. Nothing is rendered until POST .../render (or .../clips, .../cleanup, .../revoice).
Long work is a job: GET /v1/jobs/<id> with wait_s=25 waits up to 25 s. POST .../instructions with plain words ("tighten the intro") lets the server's agent do the edit; conversational agent run events follow GET /v1/agent/conversations/{{id}}/events?after=0. POST /v1/studio/animations makes a whole animated video from a topic when the operator enabled it. Details: docs/AGENT_API.md.
CLI: `video-studio studio` wraps every Studio and editing-workflow route (projects, folders, media, transcribe, transcript, edits, render, clips, cleanup, revoice, timeline, instructions, markers, compositions, audio-effects, animate, usage, capabilities, workflow) with `--json` output (docs/CLI.md).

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

## Audio polish

GET /v1/audio-polish/capabilities reports loudnorm (`-14 LUFS +/- 1.0 LU`), waveform overlay, and process-isolated speech denoise backends (RNNoise BSD-3-Clause, DeepFilterNet MIT/Apache-2.0, FFT, NLMeans).
POST /v1/audio-polish/measure measures EBU R128 loudness on an owned upload or job; POST /v1/audio-polish/normalize normalizes to `-14 LUFS +/- 1.0` and writes `loudnorm` to `verify.json`; POST /v1/audio-polish/denoise runs process-isolated noise removal; POST /v1/audio-polish/waveform renders an audio-led 9:16 H.264/AAC MP4 with optional `showwaves` waveform overlay; GET /v1/audio-polish/jobs/{{id}}/verify reads `verify.json`; GET /v1/audio-polish/jobs/{{id}}/files/<filename> downloads artifacts (strict 404 cross-tenant isolation).
CLI: `video-studio audio capabilities|measure|normalize|denoise|waveform|verify|download ... --json`.

## Declarative timeline renders

Fetch the v1 schema at GET /v1/schemas/render-spec/1. Validate a multi-track JSON spec (schema_version "1" or "2": video, image, audio, caption, text, shape, luma, motion clips with start_ms/in_ms/out_ms, spatial transform x/y/width/height/scale/rotation/anchor/crop/speed, overlay transition_in/transition_out, filters/LUTs, luma_matte, inline ProviderRef materialization via CostBudget, transitions, output, and optional output.destinations[]) with POST /v1/renders/validate (returns all errors with RFC 6901 JSON pointers) and estimate duration, quota and provider cost with POST /v1/renders/estimate.
Queue a deterministic render with POST /v1/renders (supports Idempotency-Key), poll GET /v1/renders/{{id}} (?wait_s=0..30), and inspect any timestamp with GET /v1/renders/{{id}}/frame?t=<seconds> (returns image/png).
Parameterized templates: POST/GET/PATCH/DELETE /v1/render-templates, POST /v1/render-templates/{{id}}/preview, POST /v1/render-templates/{{id}}/render, and POST /v1/render-templates/{{id}}/batch (JSON rows or CSV with typed merge variables and Idempotency-Key).
CLI: `video-studio renders init [--preset vertical|landscape|square] [--with-fx] -o spec.json`, `renders schema [-o file]`, `renders validate <spec.json>` (exits 7 if invalid), `renders estimate <spec.json>`, `renders create <spec.json> [--idempotency-key] [--wait] [--download PATH]`, `renders show <id>`, `renders frame <id> --t SECONDS -o out.png`, and `video-studio render-templates list|create|show|update|delete|preview|render|batch` (all support `--json`).

## Ingest transforms, durable Serve assets, and tenant destinations

Transcode uploaded or public-HTTPS sources into CFR proxies, WAV audio, thumbnails, and contact-sheet sprites via POST /v1/ingest/transforms (protected by SSRF checks; registers durable Serve assets).
Inspect and manage durable hosted assets (codec, dimensions, bytes, SHA-256, signed/CDN URLs, retention TTL) via GET /v1/serve/assets, GET /v1/serve/assets/{{id}}, GET /v1/serve/renders/{{id}}, and DELETE /v1/serve/assets/{{id}}.
Configure tenant-owned encrypted delivery destinations (s3, r2, gcs, azure_blob, mux, vimeo, http_push) via POST/GET /v1/destinations, GET/PATCH/DELETE /v1/destinations/{{id}}, GET /v1/destinations/{{id}}/deliveries, GET /v1/destinations/deliveries/{{id}}, and POST /v1/destinations/deliveries/{{id}}/retry, and reference them in `RenderSpec.output.destinations[]`.
CLI: `video-studio ingest transform`, `video-studio serve list|show|render|delete`, `video-studio destinations list|create|show|update|delete|deliveries|delivery|retry` (all support `--json` and `--yes`). Details: docs/DESTINATIONS.md.
Tenant media library (reusable images, clips, RGBA logos, and background music with mandatory rights attestation stored in provenance): POST /v1/media, GET /v1/media, GET /v1/media/items/{{id}}, GET /v1/media/items/{{id}}/content, DELETE /v1/media/items/{{id}}; pass `scene_media_ids`, `logo_media_id`, and `music_media_id` to POST /v1/jobs (CLI: `video-studio media list|upload|show|download|render|delete --json`).
Music videos with beat & lyric sync (librosa ISC beat-aligned cuts within one frame + ASR word-timed lyric captions from rights-attested or licensed audio): GET /v1/music-videos/capabilities, POST/GET /v1/music-videos, GET/PATCH/DELETE /v1/music-videos/{{id}}, POST /v1/music-videos/{{id}}/analyze, POST /v1/music-videos/{{id}}/sync-lyrics, GET /v1/music-videos/{{id}}/beats, GET /v1/music-videos/{{id}}/lyrics?format=json|srt|vtt, POST /v1/music-videos/{{id}}/render (CLI: `video-studio music-videos capabilities|list|create|show|update|analyze|sync-lyrics|beats|lyrics|render|delete --json`).
Google Drive watched-folder automation (strictly least-privilege `drive.file` OAuth scope, AES-256-GCM encrypted tenant tokens, idempotent folder polling into media library + render jobs, and approval-gated multipart output writeback): POST /v1/gdrive/oauth/authorize-url, POST/GET /v1/gdrive/connections, GET/PATCH/DELETE /v1/gdrive/connections/{{id}}, POST/GET /v1/gdrive/watches, GET/PATCH/DELETE /v1/gdrive/watches/{{id}}, POST /v1/gdrive/watches/{{id}}/sync, GET /v1/gdrive/items, GET /v1/gdrive/items/{{id}}, POST /v1/gdrive/items/{{id}}/writeback (CLI: `video-studio gdrive authorize-url|connections|watches|items --json`; MCP: `list_gdrive_connections`, `get_gdrive_connection`, `list_gdrive_watches`, `get_gdrive_watch`, `create_gdrive_watch`, `update_gdrive_watch`, `delete_gdrive_watch`, `sync_gdrive_watch`, `list_gdrive_items`, `get_gdrive_item`, `writeback_gdrive_item`).

## Face-tracking auto-reframe

Crop landscape videos to 9:16 (1080x1920@30fps) following the active speaker's face (MediaPipe Apache-2.0 or built-in detector) with smoothed horizontal motion and deterministic center-crop fallback recorded in `verify.json`: GET /v1/reframe/status, POST /v1/reframe (`source_upload_id` or `source_job_id`, supports `Idempotency-Key`), GET /v1/reframe, GET /v1/reframe/{{id}}, GET /v1/reframe/{{id}}/verify, and GET /v1/reframe/{{id}}/files/<filename>.
CLI: `video-studio reframe status|create|list|show|verify|download` (all support `--json` and `--yes`). MCP tools: `reframe_status`, `create_reframe`, `list_reframes`, `get_reframe`, `get_reframe_verify`.

## Webhooks

POST /v1/webhooks/secret once and store the secret; it is shown one time. A job with webhook_url gets one signed POST when it finishes.
Opt into signed job.stage webhooks per API key or tenant via PUT /v1/webhooks/config (GET /v1/webhooks/config reads current flags) or per job via webhook_events.
X-VS-Signature is `t=<unix seconds>,v1=<hex>`: HMAC-SHA256 with the secret over `<t>.<raw body>`. Deliveries can repeat: dedupe on X-VS-Delivery.
Delivery state: GET /v1/jobs/{{id}}/webhook.
Zapier, Make, and n8n REST Hook subscriptions & connectors: GET /v1/integrations/connectors, GET /v1/integrations/connectors/<connector>, POST /v1/integrations/connectors/validate, POST /v1/integrations/webhooks/verify, POST/GET /v1/webhooks/subscriptions, GET/DELETE /v1/webhooks/subscriptions/{{id}}, GET /v1/webhooks/subscriptions/{{id}}/deliveries, POST /v1/webhooks/subscriptions/{{id}}/test. CLI: `video-studio integrations connectors|export|validate|verify-webhook|subscriptions ... --json`. Details: docs/INTEGRATIONS.md.

## Media tools

GET /v1/tools lists single-purpose media tools across video, image, and audio categories (video-trim, clip-merge, speed-ramp, frame-extract, extract-audio, audio-separate, color-correct, video-diff, social-resize, checkerboard, color-extract, coordinate-find, speech-bubble, image-board, bg-remove-image, bg-remove-product, bg-remove-video, video-mask, text-behind-subject, video-upscale, frame-interpolate, depth-map, pose-map, noise-remove, stem-split, vocal-remove, transcribe, tts, voice-convert, sfx-generate, beat-analyze, bg-extend, object-remove, object-remove-video, talking-photo) and their parameter JSON Schemas. GET /v1/tools/<name> inspects one tool. POST /v1/tools/<name>/runs queues an async worker job (202) and persists outputs as tenant assets downloadable via GET /v1/jobs/<id>/files. CLI: `video-studio tools list|show|run [--local] [--json]`. Paid generative tools reserve and reconcile spend via `providers/budget.py` (`CostBudget`), and declarative HTML/Canvas scene packs (`filmstyles`, `pixelfx`) render through the canonical sandboxed headless-Chromium renderer (`graphics/render.py`). Note: `src/video_studio/tools/` (media-processing tools) is distinct from `src/video_studio/agent/tools.py` (the conversational LLM agent's tool catalog). Details: docs/TOOLS.md.

## 3D modeling & camera shots (Sculta)

GET /v1/model3d/status checks Sculta (external GPL-3.0 binary, used instead of Blender) and headless-Chromium availability.
POST /v1/model3d/eval evaluates Sculta-Pipe source into GLB/PNG/SVG artifacts plus inspect/lint JSON.
POST /v1/model3d/shot renders a GLB mesh with Three.js camera moves (turntable, dolly, orbit, reveal) and lighting presets (studio, dramatic, warm, cool, flat) into a deterministic MP4.
CLI: `video-studio model3d status | eval <file.pipe> --out x.glb --render x.png --draw x.svg | shot <glb> --move turntable --seconds 6 -o shot.mp4` (all support `--json`). Details: docs/3D.md.

## Budget & recovery

Paid provider calls, conversational agent LLM calls, and priced Studio usage share one tenant spend ledger and optional per-plan monthly USD spend cap (`VS_SPEND_CAP_<PLAN>_MONTHLY_USD`, `VS_SPEND_CAP_MODE=warn|enforce`), while synchronous CPU-heavy endpoints (`POST /v1/model3d/eval`, `/v1/model3d/shot`) enforce per-tenant `max_concurrent_cpu_ops` returning 429 `concurrency_limit_reached` + `Retry-After`.
API: GET /v1/account/spend, GET /v1/budget/summary, GET /v1/budget/reservations, GET /v1/budget/reservations/{{id}}, POST /v1/budget/reservations/{{id}}/reconcile.
CLI: `video-studio account spend [--month YYYY-MM] --json`, `video-studio budget summary|list|show|reconcile` (every subcommand supports `--json`).

## Illustrated explainer (16:9 long-form)

Plan, validate, character-check, preview, and render 16:9 1920x1080 H.264 hand-drawn illustrated-explainer videos from a chapter outline and measured VS-15-001 reference profile with a locked character sheet, reusable style profile, cue-word anchors, mid-frame contact sheet, per-shot cache/resume, non-destructive voice chapter cards, and `metadata.json` chapters.
API: GET /v1/illustrated/styles, GET /v1/illustrated/styles/<style_id>, POST /v1/illustrated/plan, POST /v1/illustrated/validate, POST /v1/illustrated/character-check, POST /v1/illustrated/contact-sheet, POST /v1/illustrated/render, GET /v1/illustrated/episodes, GET /v1/illustrated/episodes/<episode_id>.
CLI: `video-studio illustrated styles|style|plan|validate|character-check|contact-sheet|render|list|show` (all support `--json`). Details: docs/illustrate.md.

## Team workspaces, roles, sessions, and OIDC SSO

Workspaces support `owner`, `editor`, and `viewer` roles, single-use email invites, server-side `vs_session` browser sessions (replacing API-key cookies), multi-workspace switching, and OIDC SSO on the `business` plan.
API: GET /v1/team/workspace, GET/PATCH/DELETE /v1/team/members, POST/GET/DELETE /v1/team/invites, POST /v1/auth/invites/accept, POST/GET/DELETE /v1/auth/sessions, POST /v1/auth/sessions/revoke-all, POST /v1/auth/sessions/switch, GET /v1/auth/workspaces, GET/PUT/DELETE /v1/team/sso/oidc, POST /v1/auth/oidc/<slug>/start, POST /v1/auth/oidc/<slug>/callback.
CLI: `video-studio team workspace|workspaces|members|invites|sessions|sso ... --json`.

## Repeatable Playwright demo capture

Capture scripted UI workflows against deterministic synthetic fixtures (`@synthetic.invalid` / `@example.test`, zero live credentials), fail visibly with red-bannered `diagnostic_frame.png` + `failure_report.json` on broken assertions, keep target controls 100% inside the `1080x1920` vertical frame, sync narration & captions, and record canonical `Timeline` `Asset` `Provenance`.
API: POST /v1/demo-captures/fixture, POST /v1/demo-captures/script, POST /v1/demo-captures/plan-crop, POST/GET /v1/demo-captures/runs, GET /v1/demo-captures/runs/<id>, GET /v1/demo-captures/runs/<id>/timeline, GET /v1/demo-captures/runs/<id>/verify, GET /v1/demo-captures/runs/<id>/artifacts/<name> (strict 404 cross-tenant isolation).
CLI: `video-studio demo-capture fixture|script|plan-crop|run|list|show|timeline|verify|download` (all support `--json` and `--yes`).

## Motion-graphics scenes

Create, validate, preview, and render animated text and diagram scenes (`kinetic_text`, `diagram`, `bar_chart_d3`, `counter`, `filmstyles`, `pixelfx`, `three_title`) on the native `video_studio.graphics` + Pillow/FFmpeg stack (default 1080x1920 H.264 `yuv420p` + synthesized AAC audio verified by `ffprobe`, strict 404 cross-tenant isolation).
API: GET /v1/motion-graphics/templates, GET /v1/motion-graphics/templates/<id>, POST /v1/motion-graphics/validate, POST/GET /v1/motion-graphics/scenes, GET/PATCH/DELETE /v1/motion-graphics/scenes/{{id}}, POST /v1/motion-graphics/scenes/{{id}}/preview, POST /v1/motion-graphics/scenes/{{id}}/render, GET /v1/motion-graphics/scenes/{{id}}/artifacts/<filename>.
CLI: `video-studio motion-graphics templates|template|validate|create|list|show|update|delete|preview|render|download` (all support `--json`).

## Example gallery and remixable sample projects

Browse curated Video Studio-owned sample projects (every asset carries verified first-party provenance), build 'Use this' job prefills (`topic`, `template`, `voice`, `script`), download deterministic `540x960` posters or verified `1080x1920` sample renders, and manage strictly `404`-isolated tenant remix drafts and MP4 renders.
API: GET /v1/gallery/samples, GET /v1/gallery/samples/<sample_id>, GET /v1/gallery/samples/<sample_id>/video, POST /v1/gallery/samples/<sample_id>/prefill, POST/GET /v1/gallery/remixes, GET/PATCH/DELETE /v1/gallery/remixes/<remix_id>, POST /v1/gallery/remixes/<remix_id>/render, GET /v1/gallery/remixes/<remix_id>/video, GET /v1/gallery/remixes/<remix_id>/verify (plus poster PNG download via `video-studio gallery poster`).
CLI: `video-studio gallery list|show|poster|video|use|remix` (all support `--json` and `--yes`).

## Trend and idea research

Suggest video topics from official YouTube Data API v3 search with explicit source attribution, discover breakout YouTube outliers, inspect reference video metadata/chapters, and check daily quota. Tenant-sealed YouTube keys (`PUT /v1/intel/youtube-key`) take precedence over the server key; another tenant's report or channel returns 404.
API: POST/GET /v1/intel/trends, GET/DELETE /v1/intel/trends/{{id}}, POST/GET /v1/intel/outliers, GET/DELETE /v1/intel/outliers/{{id}}, GET /v1/intel/reference, GET /v1/intel/quota, PUT /v1/intel/youtube-key.
CLI: `video-studio intel trends suggest|list|show|delete`, `video-studio intel outliers discover|list|show|delete`, `video-studio intel reference <url>`, `video-studio intel quota`, `video-studio intel youtube-key set|clear` (all support `--json`). Details: docs/INTEL.md.

## CLI

Install the `video-studio` CLI and configure it non-interactively with `VS_API_URL` and `VS_API_KEY` (or `video-studio login`), plus `--no-color` / `NO_COLOR=1`.
Pass `--yes` to skip confirmation prompts on destructive or state-changing commands (`purge`, `keys revoke`, `keys rotate`, `assets delete`, `drafts delete`, `uploads delete`, `channels credential remove`, `webhooks rotate`, `publications approve`, `social accounts disconnect`, `social post approve|cancel`, `post-analytics sync|sync-experiment`), and `--json` for raw JSON output where supported (`jobs events`, `account`, `assets list`, `clips`, `webhooks status`, `production costs`, `creative compositions/still/render`, `renders`, `exports`, `post-analytics`).
Core commands: `video-studio make "<topic>"`, `video-studio watch <id>`, `video-studio jobs events <id>`, `video-studio show <id>`, `video-studio jobs`, `video-studio batch <file>`, `video-studio export <id> --preset vertical|portrait45|square|landscape [--resolution 1080p|1440p|2160p] [--fps 30|60] [--gif] [--greenscreen-captions]`, `video-studio exports capabilities|create|files`, `video-studio ask "<text>"`, `video-studio renders init|schema|validate|estimate|create|show|frame`, and `video-studio creative ...`. See docs/CLI.md.

## MCP

The MCP server (`video-studio-mcp`, stdio by default or `--http --port 8765` for Streamable HTTP) exposes tools covering videos (create_job, job_status, job_files, list_templates, list_voices, write_script, create_batch, create_experiment), declarative timeline renders (validate_render_spec, estimate_render_spec, create_render, get_render, list_render_templates, create_render_template, get_render_template, update_render_template, delete_render_template, preview_render_template, render_from_template, batch_render_from_template), drafts (create_draft, update_draft, render_draft), uploads (upload_file, list_uploads, create_caption_job), presets, clips (suggest_clips, create_magic_clips, list_magic_clips, get_magic_clips_batch, make_clips), studio editing (upload_media, transcribe, edit_transcript, render, compose_project_sources, start_editing_workflow, wait_for_job), creative elements/renders/batches, conversational agent runs/schedules/memory, channels/publications, quality scorecards (get_scorecard, run_scorecard, set_scorecard_verdict), social posts (list_social_accounts, get_social_account, create_social_post, list_social_posts, get_social_post, submit_social_post, approve_social_post, cancel_social_post, schedule_social_post), post analytics sync (get_post_analytics, get_publication_analytics, sync_post_analytics, list_experiment_publications, bind_experiment_publication, sync_experiment_analytics), film director tools (create_style_bible, use_style_bible, list_film_styles, run_film_style_test, generate_film_ideas, plan_film, approve_film, revise_film, render_film, fix_film, export_film, generate_film_thumbnails, generate_film_titles, preview_shot_frame, approve_shot_frame, render_shot_from_gate), media tools (tools_list, tools_run), 3D modeling (model3d_status, model3d_eval, model3d_shot), localization/subtitles/glossaries/dubbing (list_localize_languages, translate_job_localized, dub_job, validate_subtitles, export_subtitles, optimize_subtitles, get_glossary, upsert_glossary_terms, delete_glossary_term), audio polish (audio_polish_capabilities, audio_polish_measure, audio_polish_normalize, audio_polish_denoise, audio_polish_waveform, audio_polish_verify), tenant media library (list_library_media, upload_library_media, get_library_media, download_library_media, delete_library_media, create_job_with_library_media), repeatable Playwright demo capture (demo_capture_fixture, demo_capture_script, demo_capture_run, list_demo_capture_runs, get_demo_capture_run, get_demo_capture_timeline, get_demo_capture_verify), general research sources & originality (fetch_research_sources, list_research_sources, get_research_source, delete_research_source, verify_research_claims, check_research_originality), multi-speaker dialogues & AI news scripts (list_dialogue_voices, create_dialogue, list_dialogues, get_dialogue, update_dialogue, delete_dialogue, render_dialogue), motion-graphics scenes (list_motion_graphics_templates, get_motion_graphics_template, validate_motion_graphics_spec, create_motion_graphics_scene, list_motion_graphics_scenes, get_motion_graphics_scene, update_motion_graphics_scene, delete_motion_graphics_scene, preview_motion_graphics_scene, render_motion_graphics_scene), example gallery & remixes (list_gallery_samples, get_gallery_sample, prefill_gallery_sample, create_gallery_remix, list_gallery_remixes, get_gallery_remix, update_gallery_remix, delete_gallery_remix, render_gallery_remix, get_gallery_remix_verify), automation integrations (list_integration_connectors, get_integration_connector, validate_integration_connectors, list_webhook_subscriptions, get_webhook_subscription, create_webhook_subscription, delete_webhook_subscription, list_webhook_subscription_deliveries, test_webhook_subscription), and trend/idea research (research_trends, list_trend_reports, get_trend_report, delete_trend_report, discover_outliers, list_outlier_reports, get_outlier_report, delete_outlier_report, inspect_reference_video, get_research_quota). Tool errors return structured JSON with `code` and `retryable`.
Install the `mcp` extra of the video-studio package, set VS_API_URL and VS_API_KEY, and run `video-studio-mcp`. See docs/MCP.md for the full REST-to-MCP coverage table.

## Free public tools

Zero-login, per-IP rate-limited search-traffic tools (offline fallback when no LLM key is set; no platform video downloaders per docs/MEDIA_RIGHTS.md): GET /tools, GET /tools/{{id}} (`script-generator`, `hook-generator`, `safe-zone-checker`, `srt-vtt-converter`), GET /v1/public-tools, POST /v1/public-tools/script, POST /v1/public-tools/hooks, POST /v1/public-tools/safe-zone/check (plus 1080x1920 PNG guide export), and POST /v1/public-tools/subtitles/convert.
Authenticated tenant workspace promotion (strict 404 cross-tenant isolation): POST/GET /v1/public-tools/artifacts, GET/DELETE /v1/public-tools/artifacts/{{id}}.
CLI: `video-studio public-tools catalog|script|hooks|safe-zone|safe-zone-guide|subtitles|artifacts list|show|save|delete --json`. MCP: `list_public_tools`, `generate_public_script`, `generate_public_hooks`, `check_public_safe_zones`, `convert_public_subtitles`, `save_public_tool_artifact`, `list_public_tool_artifacts`, `get_public_tool_artifact`, `delete_public_tool_artifact`.

## Style bibles and no-voiceover animated films

Manage versioned channel rules: POST/GET/PATCH/DELETE /v1/style-bibles, POST /v1/style-bibles/{{id}}/use (CLI: `video-studio style-bible create|list|show|edit|use`).
List 23 built-in animation styles: GET /v1/films/styles; render side-by-side comparisons: POST /v1/films/style-test (CLI: `video-studio film styles`, `video-studio film style-test`).
Approval-gated film workflow: POST /v1/films/ideas (with optional reference screenshot), POST /v1/films/plan (starts `awaiting_approval`), POST /v1/films/{{id}}/approve or /revise, POST /v1/films/{{id}}/render (enforces reference-frame gate unless `skip_frame_gate: true`), POST /v1/films/{{id}}/fix, POST /v1/films/{{id}}/export, POST /v1/films/{{id}}/thumbnails (3 at 1280x720, <= 3 words), POST /v1/films/{{id}}/titles (5). Shot frame gates: POST /v1/films/shots/preview, POST /v1/films/shots/<gate_id>/approve|reject|render. CLI: `video-studio film ideas|plan|approve|revise|render|fix|export|thumbnails|titles|shot`. Details: docs/FILM_WORKFLOW.md.

## CLI reference and automation

Agents can drive all commands via `video-studio` with global flags `--format table|json|jsonl` (`--json` is an alias for `--format json`; `jsonl` emits newline-delimited JSON for lists and streams like `watch`, `make`, and `agent events`), `--no-input` (auto when stdin is not a TTY), `--url`, `--api-key`, `--idempotency-key` (forwarded on POST-creating commands), `--timeout` (HTTP request timeout in seconds, default 30), `--quiet`, `--no-color`, `--llms` / `--llms-full` (machine-readable command manifests), and `--wait`/`--no-wait` on `make`, `batch`, and `export`. Under `--format json` / `--json` / `--format jsonl`, errors emit one JSON object to stderr with top-level `code`, `message`, `retryable`, `category`, `exitCode`, `status`, and `request_id` (plus the nested `error` envelope). Semantic exit codes: 0 ok, 1 generic, 2 usage, 3 auth (401/403), 4 not found, 5 conflict (409), 6 rate limited (429), 7 validation (422), 8 server/network (5xx or transport error), 9 timeout, 130 interrupted.
Command groups include `ask --once --json` and `agent` (status, tools, conversations, send, events, runs, interrupt, steer, answer, actions, outcomes, trace, grants, tool-modes, memory, schedules, alerts, costs), `social` (accounts list|show|connect|disconnect, post create|list|show|submit|approve|schedule|cancel: TikTok, Instagram Reels, X and LinkedIn), `post-analytics` (stats, show, sync, bind, list-experiment, sync-experiment over GET /v1/analytics/posts, GET /v1/analytics/posts/<id>, POST /v1/analytics/posts/sync, GET/POST /v1/experiments/<id>/publications, and POST /v1/experiments/<id>/sync-analytics), `studio` (all 34 Studio and editing-workflow routes), `publish-adapter` (Studio publish & media compatibility adapter, drive media, publications, handoffs), `creative remote` (elements, resolve, estimate, render, batch), `renders` (init, schema, validate, estimate, create, show, frame), `render-templates` (list, create, show, update, delete, preview, render, batch), `ingest` (transform), `serve` (list, show, render, delete), `destinations` (list, create, show, update, delete, deliveries, delivery, retry), `gdrive` (authorize-url, connections list|show|create|update|delete, watches list|show|create|update|delete|sync, items list|show|writeback), `team` (workspace, workspaces, members, invites, sessions, sso), `reframe` (status, create, list, show, verify, download), `broll` (layouts, plan, compose, manifest), `media` (list, upload, show, download, render, delete), `uploads` (list, show, add --resume, put, delete), `sources` (url, pdf, social, audio, fetch, list, show, delete, verify-claims, check-originality), `demo-capture` (fixture, script, plan-crop, run, list, show, timeline, verify, download), `presets` (list, create, show, update, delete, save-from-job), `custom-templates` (list, show, create, update, delete, preview), `visual-styles` (list, tiers, show, create, update, delete), `brand-kits` (list, default, show, create, update, set-logo, set-font, set-intro, set-outro, delete), `public-tools` (catalog, script, hooks, safe-zone, safe-zone-guide, subtitles, artifacts list|show|save|delete), `music-videos` (capabilities, list, create, show, update, analyze, sync-lyrics, beats, lyrics, render, delete), `scripts`, `jobs list|show|edit|translate|events`, `scene-editor list|reorder|replace|regenerate|edit|versions`, `batches show`, `clips suggest`, `magic-clips create|list|show`, `voicebox`, `billing`, `estimate`, `dlq`, `scorecard` (show, run, verdict), `illustrated` (styles, style, plan, validate, character-check, contact-sheet, render, list, show), `gallery` (list, show, poster, video, use, remix), `motion-graphics`, `dialogues`, `integrations` (connectors, export, validate, verify-signature, subscriptions), `intel` (trends, outliers, reference, quota, youtube-key), `tools`, `model3d`, `style-bible`, `film`, `translate`, `subtitles`, `dub`, `audio`, `transcript-cuts`, `exports` (capabilities, create, files), `version --json`, and `completion bash|zsh|fish`.
Run `video-studio --llms` (or `video-studio --llms-full`) for the Markdown command manifest, `video-studio commands --json` for the complete machine-readable catalog of every command path, argument schema, global flag, exit code, and example, or `video-studio commands --markdown` for the full Markdown reference.

{cli_catalog}

## Docs

Full route reference: docs/API.md. Error catalog: docs/ERRORS.md. Agent editing API: docs/AGENT_API.md. CLI guide: docs/CLI.md. CLI reference: docs/CLI_REFERENCE.md. MCP coverage: docs/MCP.md. Ask the operator for a copy.
"""


@lru_cache(maxsize=1)
def _cli_catalog_section() -> str:
    from video_studio.cli_catalog import render_llms_section

    return render_llms_section()


def render(base_url: str) -> str:
    return TEXT.format(base=base_url.rstrip("/"), cli_catalog=_cli_catalog_section())
